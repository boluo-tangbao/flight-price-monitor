"""Follow the two-leg Ctrip results to specific fares and read their checked baggage."""

import math
import re
from collections import Counter
from time import monotonic

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from core import collection_trace as trace
from core.baggage import multi_city_baggage_verified
from core.collection import FetchFailure
from core.flight_ranking import TOP_FARES, itinerary_time_key
from core.models import MultiCityLeg, MultiCityQuote
from core.multi_city import ranked_multi_city_fares

from .ctrip_baggage import read_multi_city_rules
from .ctrip_fare_details import _priced_rows, _rule_control
from .fare_popups import DetailWait, FARE_RULE_SECONDS, FarePopup, fare_control_issue


DETAIL_SECONDS = 180
OUTBOUND_LIMIT = 18
RETURN_LIMIT = 5
OUTBOUND_SCROLLS = 8
RETURN_SCROLLS = 3
FARE_LIMIT = 8
RESELECT_WAIT_SECONDS = 12
MAX_RESULT_REOPENS = 2
PICK_FIRST = "选为第1程"
PICK_RETURN = "订票"
TOTAL = "多程含税价"
FLIGHT_NO = re.compile(r"([A-Z0-9]{2}\d{2,4})(?:\s+.+)?")
TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
STARTING_PRICE = re.compile(r"[¥￥]\s*([\d,]+(?:\.\d{1,2})?)起")


def _list_offer(text, action, price_label=TOTAL):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if action not in lines or price_label not in lines:
        return None
    price_at = lines.index(price_label) - 1
    price = STARTING_PRICE.fullmatch(lines[price_at]) if price_at >= 0 else None
    indices = [i for i, line in enumerate(lines[:price_at]) if TIME.fullmatch(line)]
    if not price or len(indices) != 2:
        return None
    departures, arrivals = indices
    numbers = [match[1] for line in lines[1:departures] if (match := FLIGHT_NO.fullmatch(line))]
    if not numbers:
        return None
    return float(price[1].replace(",", "")), MultiCityLeg(
        "/".join(numbers), lines[0], lines[departures], lines[arrivals],
        codeshare=any("共享" in line for line in lines[1:departures]),
    )


ACTION_SELECTOR = ".flight-action .btn-book"


def _flight_cards(page):
    return page.locator(".flight-box:visible").filter(has=page.locator(ACTION_SELECTOR + ":visible"))


def _has_list_action(page, action):
    texts = _flight_cards(page).locator(ACTION_SELECTOR + ":visible").all_inner_texts()
    return any(action in (line.strip() for line in text.splitlines()) for text in texts)


def _matching_schedule(cards, leg):
    return cards.filter(has_text=leg.airline).filter(has_text=leg.depart_time).filter(has_text=leg.arrive_time)


def _cards(page, action):
    cards = _flight_cards(page)
    texts = cards.evaluate_all("""(cards, {selector, returning}) => cards.map(card => {
        const controls = [...card.querySelectorAll(selector)].filter(node => node.getClientRects().length);
        if (controls.length !== 1 || (returning && controls[0].tagName !== 'BUTTON')) return null;
        return card.innerText;
    })""", {"selector": ACTION_SELECTOR, "returning": action == PICK_RETURN})
    offers = []
    for text in texts:
        if text and (offer := _list_offer(text, action)) is not None:
            price, leg = offer
            # Keep the click and fare panel tied to this flight if the list lazily adds or reorders cards.
            card = _matching_schedule(cards, leg)
            for flight in leg.flight_no.split("/"):
                card = card.filter(has_text=re.compile(rf"\b{re.escape(flight)}\b"))
            offers.append((price, leg, card, card.locator(ACTION_SELECTOR + ":visible")))
    return offers


def _carrier(leg):
    return leg.flight_no[:2]


def _ordered(offers, *, preferred_carrier=None):
    counts = Counter(item[1] for item in offers)
    ordered = sorted(((price, leg) for price, leg, _, _ in offers if counts[leg] == 1),
                     key=lambda item: (item[0], itinerary_time_key(item[1].depart_time)))
    first_by_carrier = {}
    for item in ordered:
        airline = _carrier(item[1])
        previous = first_by_carrier.setdefault(airline, item)
        # Prefer the operating airline's marketed flight as its first representative
        # when the page shows the same starting price for a shared alternative.
        if previous[0] == item[0] and previous[1].codeshare and not item[1].codeshare:
            first_by_carrier[airline] = item
    first = sorted(first_by_carrier.values(), key=lambda item: (item[0], itinerary_time_key(item[1].depart_time)))
    if preferred := first_by_carrier.get(preferred_carrier):
        first.remove(preferred)
        same_price = [item for item in ordered if item != preferred and item[0] == preferred[0]
                      and _carrier(item[1]) == preferred_carrier]
        first = [preferred, *same_price[:1], *first]
    featured = set(first)
    return first + [item for item in ordered if item not in featured]


def _reveal_cards(page, wait, action, scroll_limit, *, target=None):
    """Load successive visible batches without reissuing the itinerary search."""
    cards = _flight_cards(page)
    for attempt in range(scroll_limit + 1):
        if target is not None:
            if matched := _active_card(page, action, target):
                return matched
            # After reselecting, Ctrip may retain off-screen card shells without flight numbers.
            # Bring a matching schedule into view, then require the exact flight before clicking.
            shell = _matching_schedule(cards, target)
            if shell.count() == 1:
                shell.evaluate("node => node.scrollIntoView({block:'center'})", timeout=wait.timeout())
                if matched := wait.until(lambda: _active_card(page, action, target), 3):
                    return matched
        if attempt == scroll_limit:
            trace.coverage_gap("multi_city_card_loading_limit")
            break
        count = cards.count()
        if not count or not wait.remaining_ms():
            break
        cards.last.scroll_into_view_if_needed(timeout=wait.timeout())
        if not wait.until(lambda: cards.count() > count, 2.5):
            break
    return None if target is not None else _cards(page, action)


def _active_card(page, action, leg):
    card = _matching_schedule(_flight_cards(page), leg)
    for flight in leg.flight_no.split("/"):
        card = card.filter(has_text=re.compile(rf"\b{re.escape(flight)}\b"))
    if card.count() != 1:
        return None
    control = card.locator(ACTION_SELECTOR + ":visible")
    if control.count() != 1:
        return None
    observed = control.evaluate("""(node, returning) => {
        if (returning && node.tagName !== 'BUTTON') return null;
        return node.closest('.flight-box')?.innerText;
    }""", action == PICK_RETURN, timeout=2000)
    offer = _list_offer(observed, action) if observed else None
    return (card, control) if offer and offer[1] == leg else None


def _prioritize(ordered, limit, hints):
    present = {leg for _, leg in ordered}
    leading = [leg for leg in dict.fromkeys(hints) if leg in present]
    return list(dict.fromkeys([*leading, *(leg for _, leg in ordered[:limit])]))


def _chosen_first(body, segments, leg, unambiguous):
    _, marker, selected = body.partition("已选航程")
    if not marker:
        return False
    header, separator, second = selected.partition("第二程：")
    if not separator:
        return False
    _, back_month, back_day = segments[1].date.split("-")
    if not re.search(rf"(?<!\d)0?{int(back_month)}月0?{int(back_day)}日", " ".join(second.splitlines()[:3])):
        return False
    lines = {line.strip() for line in header.splitlines()}
    numbers = {match[1] for line in lines if (match := FLIGHT_NO.fullmatch(line))}
    if numbers and numbers != set(leg.flight_no.split("/")):
        return False
    _, month, day = segments[0].date.split("-")
    return bool((numbers or unambiguous) and leg.airline in lines
                and any(re.fullmatch(rf"0?{int(month)}月0?{int(day)}日\s+{leg.depart_time}", line) for line in lines)
                and any(line.endswith(" " + leg.arrive_time) for line in lines))


def _fare_rows(card):
    parent = card.locator("..")
    if parent.locator(".flight-box:visible").count() != 1:
        return None
    panel = parent.locator(".flight-seats:visible")
    if panel.count() != 1 or panel.locator('[aria-busy="true"]:visible').count():
        return None
    rows = panel.locator(".seat-row:visible")
    return rows if rows.count() else None


def _restore_outbound_list(page, wait, edit, reopen, first_stage):
    page.evaluate("window.scrollTo(0, 0)")
    if edit.count() == 1:
        try:
            edit.click(timeout=wait.timeout())
        except BrowserTimeout:
            pass
        scrolled = False

        def ready():
            nonlocal scrolled
            if not scrolled and first_stage():
                page.evaluate("window.scrollTo(0, 0)")
                scrolled = True
            return _has_list_action(page, PICK_FIRST)

        if wait.until(ready, RESELECT_WAIT_SECONDS):
            return True
        trace.note(candidates=_flight_cards(page).count(), return_heading_visible=not first_stage())
    if reopen is None or not wait.remaining_ms():
        return False
    wait.access(wait.timeout())
    trace.count("outbound_search_recoveries")
    reopen(wait.timeout(15000))
    return bool(wait.until(lambda: _has_list_action(page, PICK_FIRST), 10))


def _pair_fares(popup, wait, card, control, url, segments, legs, max_price):
    try:
        if _fare_rows(card) is None:
            control.click(timeout=wait.timeout())
        rows = wait.until(lambda: _fare_rows(card), 8)
    except BrowserTimeout:
        trace.coverage_gap("multi_city_fare_panel_timeout")
        return
    if rows is None:
        trace.coverage_gap("multi_city_fare_rows_missing")
        return
    prices = [(price, text) for price, text in _priced_rows(rows)
              if text.strip().startswith("经济舱") and math.isfinite(price) and price > 0]
    eligible = [(price, text) for price, text in prices if max_price is None or price <= max_price]
    trace.count("exact_fares_above_rank_cutoff", len(prices) - len(eligible))
    if not prices:
        trace.coverage_gap("multi_city_fare_price_missing")
    for price, fare_text in eligible[:FARE_LIMIT]:
        trace.count("fares_scanned")

        def rule_control():
            current = _fare_rows(card)
            if current is not None:
                match = _rule_control(current, fare_text, price, False, wait)
                return match[0] if match else None
            return None

        try:
            with wait.within(FARE_RULE_SECONDS):
                reason = popup.open(rule_control)
                if reason is None:
                    rules = read_multi_city_rules(popup, segments)
                    if rules is not None:
                        trace.count("multi_city_rules_verified")
                        quote = MultiCityQuote("ctrip", price, url, legs, checked_baggage=rules,
                                               price_basis="selected_multicity_tax")
                        if multi_city_baggage_verified(quote):
                            yield quote
                            # Later rows cannot improve the price or time of this same flight pair.
                            return
                        continue
                trace.coverage_gap("multi_city_rules_unverified")
        except BrowserTimeout:
            trace.coverage_gap("multi_city_rules_timeout")
        except BrowserError as error:
            if fare_control_issue(error) is None:
                raise
            trace.coverage_gap("multi_city_rules_unverified")
    if len(eligible) > FARE_LIMIT:
        trace.coverage_gap("multi_city_fare_limit")


def read_fares(page, segments, url, check_context, *, base=None, hints=(), logger=None, reopen=None):
    body = ""

    def access(timeout):
        nonlocal body
        body = check_context(timeout)

    wait = DetailWait(page, monotonic() + DETAIL_SECONDS, access)
    popup = FarePopup(page, wait, "ctrip")
    quotes = [base] if base else []
    best = []
    remaining_reopens = MAX_RESULT_REOPENS if reopen is not None else 0
    trace.plan_count("searches", remaining_reopens)

    def recover(timeout):
        nonlocal remaining_reopens
        remaining_reopens -= 1
        reopen(timeout)

    try:
        trace.step("select_outbound")
        offers = wait.until(lambda: _cards(page, PICK_FIRST), 10) or []
        if offers:
            offers = _reveal_cards(page, wait, PICK_FIRST, OUTBOUND_SCROLLS)
        outbound = _ordered(offers)
        trace.count("outbounds_discovered", len(outbound))
        trace.count("outbound_carriers_discovered", len({_carrier(leg) for _, leg in outbound}))
        choices = Counter((leg.airline, leg.depart_time, leg.arrive_time) for _, leg in outbound)
        if not outbound:
            trace.coverage_gap("multi_city_outbound_missing")
        if len(outbound) > OUTBOUND_LIMIT:
            trace.coverage_gap("multi_city_outbound_limit")
        edit = page.get_by_text("修改航班", exact=True).and_(page.locator(":visible"))
        for first in _prioritize(outbound, OUTBOUND_LIMIT, (pair[0] for pair in hints)):
            if not wait.remaining_ms():
                break
            trace.step("select_outbound", flight_no=first.flight_no)
            access(wait.timeout())
            if "已选航程" in body and not _has_list_action(page, PICK_FIRST):
                trace.step("restore_outbound_list", flight_no=first.flight_no)
                if not _restore_outbound_list(page, wait, edit, recover if remaining_reopens else None,
                                              lambda: "已选航程" not in body):
                    trace.coverage_gap("multi_city_outbound_list_not_restored")
                    break
                # Switching stages can retain the scroll offset of the previously expanded return fare.
                page.evaluate("window.scrollTo(0, 0)")
                trace.step("select_outbound", flight_no=first.flight_no)
            active = _reveal_cards(page, wait, PICK_FIRST, OUTBOUND_SCROLLS, target=first)
            if not active:
                trace.coverage_gap("multi_city_outbound_not_matched")
                continue
            access(wait.timeout())
            active[1].click(timeout=wait.timeout())
            unique = choices[(first.airline, first.depart_time, first.arrive_time)] == 1
            selected = wait.until(lambda: _chosen_first(body, segments, first, unique), 12)
            if selected:
                # The result surface can inherit the scroll offset of the chosen outbound card.
                page.evaluate("window.scrollTo(0, 0)")
            returns = wait.until(lambda: _cards(page, PICK_RETURN), 10) if selected else None
            if not returns:
                trace.coverage_gap("multi_city_selected_outbound_not_matched")
                continue
            trace.count("outbounds_selected")
            trace.step("select_return", flight_no=first.flight_no)
            returns = _reveal_cards(page, wait, PICK_RETURN, RETURN_SCROLLS)
            ordered = _ordered(returns, preferred_carrier=_carrier(first))
            planned = _prioritize(ordered, RETURN_LIMIT, (back for out, back in hints if out == first))
            trace.note(candidates=len(ordered), planned_candidates=len(planned))
            if len(ordered) > len(planned):
                trace.coverage_gap("multi_city_return_limit")
            for second in planned:
                if not wait.remaining_ms():
                    break
                trace.step("expand_fares", flight_no=first.flight_no, return_flight_no=second.flight_no)
                access(wait.timeout())
                if not _chosen_first(body, segments, first, unique):
                    raise FetchFailure("unverified", "multi_city_selected_outbound_not_matched")
                active = _active_card(page, PICK_RETURN, second)
                if active:
                    trace.count("pairs_scanned")
                    cutoff = best[-1].price if len(best) == TOP_FARES else None
                    found = list(_pair_fares(popup, wait, *active, url, segments, (first, second), cutoff))
                    if found:
                        previous_count = len(best)
                        quotes.extend(found)
                        best = ranked_multi_city_fares(quotes)
                        if previous_count == 0:
                            trace.milestone("first_verified_offer_ms")
                            if logger:
                                logger.info("[多程托运] 已核实首个含各段托运的组合 ¥%.2f", best[0].price)
                        if previous_count < TOP_FARES == len(best):
                            trace.milestone("three_verified_offers_ms")
                            if logger:
                                logger.info("[多程托运] 三个已核实组合已齐备，当前最低 ¥%.2f；继续核对其余候选",
                                            best[0].price)
                else:
                    trace.coverage_gap("multi_city_return_not_matched")
        if not wait.remaining_ms():
            raise FetchFailure("timeout", "multi_city_fare_deadline")
    except FetchFailure as error:
        raise FetchFailure(error.status, str(error), prices=quotes) from error
    except BrowserTimeout as error:
        raise FetchFailure("timeout", "multi_city_fare_timeout", prices=quotes) from error
    except BrowserError as error:
        raise FetchFailure("error", "multi_city_fare_browser_error", prices=quotes) from error
    if not quotes:
        raise FetchFailure("unverified", "multi_city_no_verified_fare")
    trace.complete()
    return quotes
