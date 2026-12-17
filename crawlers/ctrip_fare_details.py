"""Read a bounded sample of Ctrip returns using the current flight and fare DOM."""
import json
import re
from dataclasses import replace
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from core import collection_trace as trace
from core.baggage import baggage_total
from core.collection import FetchFailure
from core.flight_ranking import departure_preference, first_listed_departure
from .ctrip_baggage import included_baggage, read_rules
from .fare_popups import DetailWait, FarePopup, FARE_RULE_SECONDS, fare_control_issue


DETAIL_SECONDS = 60
OUTBOUND_SECONDS = 10
RETURN_SECONDS = 12
EXPAND_SECONDS = 8
PRICE_SECONDS = 5
RETURN_LIMIT = 3
FARE_LIMIT = 2
MONEY = re.compile(r"^¥\s*([\d,]+(?:\.\d{1,2})?)$", re.M)
FLIGHT = re.compile(r"^([A-Z0-9]{2}\d{1,4})(?=\s|$)", re.M)
START = re.compile(r"^¥\s*([\d,]+)\s*起$", re.M)
INLINE_CHECKED = re.compile(
    r"无免费托运行李(?:额)?|托运行李总重不超过\s*\d+(?:\.\d+)?\s*(?:公斤|kg)", re.I)
NO_RESULTS = re.compile(
    r"^(?:暂无|没有|未找到)(?:符合条件的|可售的?|可用的?)?(?:航班|机票)(?:\s*$|[。！！，,.])", re.M)
LOADING = re.compile(r"正在(?:搜索|查询|加载)|航班加载中|票价加载中")
OUTBOUND = "选为去程"
RETURN = "订票"


def _card(page, flight):
    return page.locator(".flight-box:visible").filter(
        has=page.get_by_text(re.compile(rf"^{re.escape(flight)}(?=\s|$)")).and_(page.locator(":visible")))


def _flight_action(page, action):
    return page.get_by_text(action, exact=True).and_(page.locator(":visible:not(.flight-seats *)"))


def _flight_cards(page, action):
    buttons = _flight_action(page, action)
    cards = page.locator(".flight-box:visible").filter(has=buttons)
    options = []
    for text in cards.all_inner_texts():
        number, price = FLIGHT.search(text), START.search(text)
        if number and price and "往返含税价" in text:
            control = _card(page, number[1]).filter(has=buttons).locator(buttons)
            if control.count() == 1 and control.is_visible() and _card(page, number[1]).count() == 1:
                options.append((float(price[1].replace(",", "")), number[1], first_listed_departure(text)))
    return sorted(options, key=lambda option: (option[0], departure_preference(option[2]), option[1]))


def _fare_rows(page, inbound):
    card = _card(page, inbound)
    if card.count() != 1:
        return None
    parent = card.locator("..")
    if parent.locator(".flight-box:visible").count() != 1:
        return None
    panel = parent.locator(".flight-seats:visible")
    busy = page.locator('[aria-busy="true"]:visible')
    if panel.count() != 1 or panel.and_(busy).count() or panel.locator(busy).count():
        return None
    rows = panel.locator(".seat-row:visible")
    return rows if rows.count() else None


def _row_price(text):
    amounts = MONEY.findall(text)
    return float(amounts[0].replace(",", "")) if len(amounts) == 1 else None


def _priced_rows(rows):
    priced = []
    for text in rows.all_inner_texts():
        if (price := _row_price(text)) is not None:
            priced.append((price, text))
    return sorted(priced, key=lambda row: row[0])


def _fare_identity(text):
    # This promotion loads after the fare rows and can replace their DOM nodes.
    text = re.sub(r"赠外币兑换券[ \t]*$", "", text, flags=re.M)
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def _matching_rows(texts, fare_text, price, allow_refresh):
    identity = _fare_identity(fare_text)
    matches = [i for i, text in enumerate(texts) if _fare_identity(text) == identity]
    if not matches and allow_refresh:
        same_price = [i for i, text in enumerate(texts) if _row_price(text) == price]
        if len(same_price) == 1 and texts[same_price[0]].strip().startswith("经济舱"):
            # Permit additional display lines only. Existing fare terms must
            # still occur in order even when there is just one row at this price.
            remaining = iter(_fare_identity(texts[same_price[0]]))
            if all(line in remaining for line in identity):
                return same_price
    return matches


def _rule_control(rows, fare_text, price, allow_refresh, wait):
    texts = rows.all_inner_texts()
    matches = _matching_rows(texts, fare_text, price, allow_refresh)
    trace.note(matching_fare_rows=len(matches))
    if len(matches) != 1:
        trace.note(fare_control_match="row_missing" if not matches else "rows_ambiguous")
        return None
    fare = rows.nth(matches[0])
    visible = rows.page.locator(":visible")
    link = fare.get_by_text("行李规定", exact=True).and_(visible)
    if not link.count() and (inline := INLINE_CHECKED.search(texts[matches[0]])):
        link = fare.get_by_text(inline[0], exact=True).and_(visible)
    count = link.count()
    trace.note(visible_rule_controls=count)
    if count != 1:
        trace.note(fare_control_match="control_missing" if not count else "controls_ambiguous")
        return None
    control = link.element_handle(timeout=wait.timeout())
    # Locators can re-resolve after a re-render. Check the actual handle against
    # all current rows of this return panel in a single DOM observation.
    snapshot = rows.evaluate_all("""(rows, control) => ({
        owner: rows.indexOf(control.closest('.seat-row')),
        texts: rows.map(row => row.innerText)
    })""", control)
    owner = snapshot["owner"]
    current = snapshot["texts"]
    if owner < 0 or _matching_rows(current, fare_text, price, allow_refresh) != [owner]:
        trace.note(fare_control_match="owner_changed")
        return None
    trace.note(fare_control_match="exact" if _fare_identity(current[owner]) == _fare_identity(fare_text)
               else "refreshed")
    return control, current[owner]


def _quote(original, inbound, price, fare_text, legs, return_depart_time):
    offer = {"itinerary_confirmed": True, "tax_inclusive_ticket_confirmed": True, **legs}
    if fare_text.strip().startswith("经济舱"):
        offer["cabin"] = "economy"
    if inline := INLINE_CHECKED.search(fare_text):
        offer["fare_rule"] = inline[0]
    quote = replace(original, price=price, return_flight_no=inbound, return_depart_time=return_depart_time,
                    price_basis="selected_round_trip_tax", baggage_offer=offer)
    return replace(quote, extra=json.dumps({
        "return_flight_no": inbound, "baggage_offer": offer,
        "baggage_inclusive_total": baggage_total(quote)}, ensure_ascii=False))


def read_details(page, fallback, check_access, diagnostics):
    confirmed, return_estimates = [], []
    status = "ok"
    stage = "outbound_card"
    last_body = ""
    expected = urlsplit(fallback[0].source_url if fallback else "")

    def access(timeout):
        nonlocal last_body
        last_body = page.inner_text("body", timeout=timeout)
        check_access(last_body, page.url, None, "fare_details")
        actual = urlsplit(page.url)
        if expected.netloc and (
                (actual.netloc, actual.path) != (expected.netloc, expected.path)
                or parse_qs(actual.query).get("depdate") != parse_qs(expected.query).get("depdate")):
            raise FetchFailure("error", "fare_details_search_context_changed")

    wait = DetailWait(page, monotonic() + DETAIL_SECONDS, access)
    popup = FarePopup(page, wait, "ctrip")

    def record_failure(outcome, evidence, *, interrupts=True):
        nonlocal status
        trace.issue(outcome, evidence, interrupts=interrupts)
        if status in ("ok", "parse_error") or outcome in ("timeout", "error"):
            status = outcome
            diagnostics["detail_evidence"] = evidence

    def cards_ready(action, *, previous=None):
        if NO_RESULTS.search(last_body):
            raise FetchFailure("parse_error", "fare_details_explicit_no_results")
        if previous is not None and _flight_action(page, OUTBOUND).count():
            return None
        found = _flight_cards(page, action)
        if found and (previous is None or frozenset(found) != previous):
            if action != OUTBOUND or _card(page, found[0][1]).locator(
                    _flight_action(page, action)).is_enabled(timeout=wait.timeout()):
                return found
        return None

    def missing(reason):
        if LOADING.search(last_body):
            raise FetchFailure("timeout", f"fare_details_{stage}_loading_timeout")
        action = OUTBOUND if stage == "outbound_card" else RETURN
        controls = _flight_action(page, action).count()
        if controls:
            trace.note(candidates=controls)
            return FetchFailure("parse_error", f"fare_details_{stage}_layout_unrecognized")
        return FetchFailure("parse_error", reason)

    try:
        trace.step("select_outbound")
        with wait.within(OUTBOUND_SECONDS):
            outgoing = wait.until(lambda: cards_ready(OUTBOUND), OUTBOUND_SECONDS)
            trace.note(candidates=len(outgoing or ()))
            if not outgoing:
                raise missing("outbound_card_not_found")
            trace.plan_count("outbounds_targeted", 1)
            _, outbound, _ = outgoing[0]
            trace.note(flight_no=outbound)
            original = next((q for q in fallback if q.flight_no == outbound), None)
            if original is None:
                raise FetchFailure("parse_error", "outbound_card_not_matched")
            previous = frozenset(_flight_cards(page, RETURN))
            _card(page, outbound).locator(_flight_action(page, OUTBOUND)).click(timeout=wait.timeout())
        stage = "return_cards"
        trace.step("select_return", flight_no=outbound)
        # Require the outbound action surface to go away and a return cohort
        # with booking controls to appear after clicking this specific flight.
        returns = wait.until(lambda: cards_ready(RETURN, previous=previous), RETURN_SECONDS)
        trace.note(candidates=len(returns or ()), planned_candidates=min(len(returns or ()), RETURN_LIMIT))
        if not returns:
            raise missing("return_cards_not_found")
        trace.count("outbounds_selected")
        trace.plan_count("pairs_targeted", min(len(returns), RETURN_LIMIT))
        return_estimates = [replace(original, price=price, return_flight_no=inbound, return_depart_time=clock,
                                    extra=json.dumps({"return_flight_no": inbound}))
                            for price, inbound, clock in returns[:RETURN_LIMIT]]
        for _, inbound, clock in returns[:RETURN_LIMIT]:
            pair = {"flight_no": outbound, "return_flight_no": inbound}
            stage = "expand_return"
            trace.step("expand_fares", **pair)
            if not wait.remaining_ms():
                record_failure("timeout", "fare_details_deadline")
                break
            access(wait.timeout())
            if _flight_action(page, OUTBOUND).count():
                raise FetchFailure("parse_error", "return_context_lost")
            try:
                with wait.within(EXPAND_SECONDS):
                    # The final reservation button is not a detail control.
                    control = _card(page, inbound).locator(_flight_action(page, RETURN))
                    if _fare_rows(page, inbound) is None:
                        actionable = wait.until(lambda: control.count() == 1 and control.is_visible()
                                                and control.is_enabled(timeout=wait.timeout()), EXPAND_SECONDS)
                        if not actionable:
                            record_failure("timeout", "fare_details_expand_return_timeout")
                            continue
                        trace.count("pairs_attempted")
                        control.click(timeout=wait.timeout())
                    rows = wait.until(lambda: _fare_rows(page, inbound), EXPAND_SECONDS)
                    if rows is None:
                        record_failure("timeout", "fare_rows_not_found")
                        continue
            except BrowserTimeout:
                record_failure("timeout", "fare_details_expand_return_timeout")
                continue
            diagnostics["expanded_return_options"] += 1
            trace.count("pairs_scanned")
            stage = "fare_price"
            trace.step("read_fare_prices", **pair)

            def prices_ready():
                current = _fare_rows(page, inbound)
                return _priced_rows(current) if current is not None else None

            priced = wait.until(prices_ready, PRICE_SECONDS) or []
            trace.note(valid_quotes=len(priced), fare_limit=min(len(priced), FARE_LIMIT))
            trace.plan_count("fares_targeted", min(len(priced), FARE_LIMIT))
            if not priced:
                record_failure("parse_error", "fare_price_not_found")
            for price, fare_text in priced[:FARE_LIMIT]:
                stage = "baggage_rules"
                trace.step("read_checked_baggage", price_cny=price, **pair)
                legs = {}
                observed_text = fare_text
                allow_refresh = (fare_text.strip().startswith("经济舱") and
                                 sum(p == price for p, _ in priced) == 1)

                def current_rule_control():
                    nonlocal observed_text
                    rows = _fare_rows(page, inbound)
                    if rows is not None:
                        match = _rule_control(rows, fare_text, price, allow_refresh, wait)
                        if match is not None:
                            control, observed_text = match
                            return control
                    else:
                        trace.note(fare_control_match="return_panel_missing")
                    return None

                try:
                    with wait.within(FARE_RULE_SECONDS):
                        access(wait.timeout())
                        reason = popup.open(current_rule_control, click_if_missing=True)
                        if reason == "popup_ownership_unconfirmed" and wait.remaining_ms() > 1000:
                            trace.note(popup_retries=1)
                            reason = popup.open(current_rule_control, click_if_missing=True, retry_same_fare=True)
                        if reason is None:
                            reason = read_rules(popup, original.from_city, original.to_city, legs)
                        if reason:
                            record_failure("parse_error", reason, interrupts=False)
                except BrowserTimeout:
                    record_failure("timeout", "fare_details_baggage_timeout", interrupts=False)
                except BrowserError as error:
                    issue = fare_control_issue(error)
                    if issue is None:
                        raise
                    legs.clear()
                    record_failure("parse_error", issue, interrupts=False)
                finally:
                    trace.baggage_observation(legs)
                    trace.count("fares_scanned")
                    confirmed.append(_quote(original, inbound, price, observed_text, legs, clock))
        if wait.remaining_ms():
            trace.complete()
        else:
            record_failure("timeout", "fare_details_deadline")
    except FetchFailure as error:
        status = error.status
        reason = str(error).split(";", 1)[0]
        trace.issue(status, reason if re.fullmatch(
            r"fare_details_(?:search_context_changed|explicit_no_results|"
            r"(?:outbound_card|return_cards)_(?:loading_timeout|layout_unrecognized))|"
            r"outbound_card_not_(?:found|matched)|return_cards_not_found|return_context_lost|"
            r"http_rejected|verification_page|verification_marker|login_page", reason) else None)
        diagnostics["detail_evidence"] = str(error)
    except BrowserTimeout:
        record_failure("timeout", f"fare_details_{stage}_timeout")
    except BrowserError:
        record_failure("error", f"fare_details_{stage}_error")
    diagnostics["detail_status"] = status
    diagnostics["fare_options"] = len(confirmed)
    diagnostics["fare_options_missing_baggage_rules"] = sum(
        not {"outbound", "inbound"} <= q.baggage_offer.keys() for q in confirmed)
    detailed_returns = {q.return_flight_no for q in confirmed}
    quotes = confirmed + [q for q in return_estimates if q.return_flight_no not in detailed_returns]
    if len(quotes) < 3:
        quotes += [q for q in fallback if not quotes or q.flight_no != quotes[0].flight_no]
    if status != "ok":
        raise FetchFailure(status, diagnostics.get("detail_evidence", "fare_details_" + status), prices=quotes)
    return quotes
