"""Read public Fliggy desktop fare cards and their adult baggage tables."""

import math
import re
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from core.collection import FetchFailure
from core.flight_ranking import departure_preference, first_listed_departure
from core.models import RoundTripQuote
from .fare_tables import visible_table_rows
from .fare_popups import DetailWait, FarePopup, FARE_RULE_SECONDS, RULE_SECONDS, fare_control_issue


RULE_LINK = re.compile(r"^退改签规则\s*及\s*行李额$")
FLIGHT_NUMBER = re.compile(r"(?<![A-Z0-9])(?:[A-Z][A-Z0-9]|[0-9][A-Z])\d{1,4}(?![A-Z0-9])")
CALCULATED_TAX_PRICE = re.compile(r"往返\s*含税(?:价(?:格)?)?\s*¥\s*(\d[\d,]*(?:\.\d{1,2})?)")
AMOUNT = re.compile(r"¥\s*(\d[\d,]*(?:\.\d{1,2})?)")
BLOCKED_PATH = re.compile(r"_____tmd_____|/punish(?:/|$)|/captcha(?:/|$)", re.I)
VERIFY_TEXT = re.compile(r"请完成.{0,12}验证|滑动验证|安全验证")
LOGIN_TEXT = re.compile(r"请先登录|扫码登录|登录后(?:查看|查询)(?:航班|机票)")
LOGIN_HOSTS = {"login.taobao.com", "login.fliggy.com", "passport.alitrip.com"}


def _normalize(value):
    return unicodedata.normalize("NFKC", value).strip()


def _number(value):
    price = float(value.replace(",", ""))
    return price if math.isfinite(price) and price > 0 else None


def _allowance(value):
    value = _normalize(value)
    none = re.search(r"(?:无|不含)免费托运(?:行李(?:额度|额)?)?", value)
    pieces = re.findall(r"(?:每人可)?免费托运(?:行李)?件数\s*:\s*(\d+)\s*件", value)
    weights = re.findall(r"(?:可)?免费托运(?:的)?重量\s*:\s*(?:总重\s*)?(\d+(?:\.\d+)?)\s*(?:kg|公斤|千克)(\s*/\s*件)?",
                         value, re.I)
    if len(set(pieces)) > 1 or len(set(weights)) > 1 or (none and (pieces or weights)):
        return {}
    if none:
        return {"rule": "无免费托运", "no_free": True}
    if re.search(r"另购|另付|需(?:加购|付费)|不包含|不免费|收费托运", value):
        return {}
    weight = weights[0] if weights else None
    count = int(pieces[0]) if pieces else 0
    kg = float(weight[0]) if weight else 0
    if (pieces and count <= 0) or (weight and (not math.isfinite(kg) or kg <= 0)) or not (count or kg):
        return {}
    if weight and weight[1] and not count:
        return {}
    text = f"{count}件" if count else ""
    if kg:
        text += (f"，每件 {kg:g} kg" if weight[1] else f"{'，总重 ' if count else ''}{kg:g} kg")
    return {"confirmed": True, "pieces": count, "weight_kg": kg, "additional_fee_cny": 0,
            "weight_basis": "per_piece" if weight and weight[1] else "total",
            "rule": text, "source": "fliggy_adult_checked_table"}


def _adult_checked_rules(tables, city_from, city_to):
    return _parse_checked_rules(tables, city_from, city_to)[0]


def _parse_checked_rules(tables, city_from, city_to):
    route = {f"{city_from}-{city_to}": "outbound", f"{city_to}-{city_from}": "inbound"}
    rules, conflicts, unsupported = {}, set(), set()
    for table in tables:
        for row in table:
            if len(row) != 4:
                continue
            direction, passenger, baggage, text = map(_normalize, row)
            direction = re.sub(r"\s+", "", direction)
            direction = re.sub(r"[—–→至]", "-", direction)
            leg = route.get(direction)
            if leg and passenger == "成人" and baggage == "托运行李":
                rule = _allowance(text)
                if rule:
                    if leg in rules and rule != rules[leg]:
                        conflicts.add(leg)
                    rules[leg] = rule
                else:
                    unsupported.add(leg)
    valid = {leg: rule for leg, rule in rules.items() if leg not in conflicts | unsupported}
    reason = ("rule_conflict" if conflicts else "rule_format_unsupported" if unsupported else
              "rule_direction_missing" if len(valid) != 2 else None)
    return valid, reason


def _text_baggage_rows(text, city_from, city_to):
    """Expand a rendered baggage grid, including its route/passenger groups."""
    routes = {f"{city_from}-{city_to}", f"{city_to}-{city_from}"}
    rows = []
    direction = passenger = baggage = ""
    values = []

    def flush():
        if direction and passenger and baggage and values:
            rows.append((direction, passenger, baggage, "\n".join(values)))
        values.clear()

    for line in text.splitlines():
        line = _normalize(line)
        if not line:
            continue
        route = re.sub(r"[—–→至]", "-", re.sub(r"\s+", "", line))
        if route in routes:
            flush()
            direction, passenger, baggage = route, "", ""
        elif line in ("成人", "儿童", "婴儿"):
            flush()
            passenger, baggage = line, ""
        elif line in ("个人物品", "手提行李", "托运行李"):
            flush()
            baggage = line
        elif baggage:
            values.append(line)
    flush()
    return tuple(rows)


def check_access(page, expected_url, status=None, *, timeout=3500):
    actual, expected = map(urlsplit, (page.url, expected_url))
    if status == 401 or actual.hostname in LOGIN_HOSTS:
        raise FetchFailure("login_required", "fliggy_desktop_login_required")
    if status in (403, 429):
        raise FetchFailure("blocked", f"fliggy_desktop_http_{status}")
    if _visible_verification(page):
        raise FetchFailure("blocked", "fliggy_desktop_verification_required")
    if status is not None and status >= 400:
        raise FetchFailure("error", "fliggy_desktop_http_error")
    required = ("tripType", "depDate", "arrDate")
    actual_params, expected_params = map(parse_qs, (actual.query, expected.query))

    def city(params, prefix):
        values = [params[key] for key in (prefix + "City", prefix + "CityCode") if key in params]
        return values[0] if values and all(value == values[0] for value in values) else None

    if ((actual.scheme, actual.hostname, actual.path) != (expected.scheme, expected.hostname, expected.path)
            or any(actual_params.get(key) != expected_params.get(key) for key in required)
            or any(city(actual_params, prefix) is None or city(actual_params, prefix) != city(expected_params, prefix)
                   for prefix in ("dep", "arr"))):
        raise FetchFailure("unverified", "fliggy_desktop_round_trip_page_not_matched")
    body = page.locator("body").inner_text(timeout=timeout)
    if VERIFY_TEXT.search(body):
        raise FetchFailure("blocked", "fliggy_desktop_verification_required")
    if "访问受限" in body:
        raise FetchFailure("blocked", "fliggy_desktop_access_denied")
    if LOGIN_TEXT.search(body):
        raise FetchFailure("login_required", "fliggy_desktop_login_required")


def browser_failure(error):
    message = str(error)
    if "Element is not attached to the DOM" in message:
        return FetchFailure("error", "fliggy_desktop_control_detached")
    if "Target page, context or browser has been closed" in message:
        return FetchFailure("error", "fliggy_desktop_target_closed")
    if "Execution context was destroyed" in message or "Frame was detached" in message:
        return FetchFailure("error", "fliggy_desktop_context_changed")
    return FetchFailure("error", "fliggy_desktop_browser_error")


def _visible_verification(page):
    """A completed challenge can leave its hidden iframe attached."""
    for frame in page.frames:
        if not BLOCKED_PATH.search(urlsplit(frame.url).path):
            continue
        while frame.parent_frame is not None:
            if not frame.frame_element().is_visible():
                break
            frame = frame.parent_frame
        else:
            return True
    return False


def _flight_options(page, action):
    options = {}
    duplicate = set()
    for card in page.locator(".flightItem:visible").filter(has=action).all():
        heading = " ".join(card.locator('[aria-label^="航班号"]:visible').all_inner_texts())
        numbers = set(FLIGHT_NUMBER.findall(heading))
        if len(numbers) != 1:
            continue
        number = numbers.pop()
        if number in options:
            duplicate.add(number)
        text = card.inner_text(timeout=3500)
        match = CALCULATED_TAX_PRICE.search(_normalize(text))
        options[number] = (card, _number(match[1]) if match else None, first_listed_departure(text))
    return {number: option for number, option in options.items() if number not in duplicate}


def _selected_direction(control, flight, depart, other_control):
    if control.count() != 1:
        return False
    banner = control.evaluate("""(node, other) => {
        for (let parent = node.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
            const text = parent.innerText || '';
            if (text.includes(other)) break;
            if (text.includes('已选定') && text.includes('出发')) return text;
        }
        return '';
    }""", other_control, timeout=3500)
    return (flight in FLIGHT_NUMBER.findall(banner)
            and re.search(rf"出发\s*[:：]?\s*{re.escape(depart)}(?:\s|$)", banner) is not None)


_FARE_TEXT = r"""node => {
        for (let parent = node.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
            const text = parent.innerText || '';
            if ((text.match(/退改签规则\s*及\s*行李额/g) || []).length > 1) break;
            if (text.includes('往返总价') || text.includes('往返含税总价')) return text;
        }
        return '';
    }"""


def _fare_text(link):
    return link.evaluate(_FARE_TEXT)


def _fare_price(text, tax_display):
    text = _normalize(text)
    if not (re.search(r"去程\s*经济舱", text) and re.search(r"返程\s*经济舱", text)):
        return None
    if not ("往返含税总价" in text or (tax_display and "往返总价" in text)):
        return None
    if re.search(r"另付|另收|礼包|返现|优惠券|券后", text):
        return None
    amounts = AMOUNT.findall(text)
    return _number(amounts[0]) if len(amounts) == 1 else None


def _read_fare_rules(popup, link, text, city_from, city_to, legs):
    from core import collection_trace as trace

    with popup.wait.within(FARE_RULE_SECONDS):
        popup.wait.access(popup.wait.timeout())
        reason = popup.open(link, matches_fare=lambda node: node.evaluate(_FARE_TEXT) == text)
        if reason:
            return reason

        def read_table():
            nonlocal reason
            root = popup.current()
            if not root:
                reason = "popup_ownership_unconfirmed"
                return None
            if root["too_large"]:
                legs.clear()
                reason = "rule_text_limit_exceeded"
                return True
            tables = visible_table_rows(popup.locate(root), strict_visibility=True)
            # Known Rax div/span layouts expose the grid as visible text.
            if not tables:
                text = popup.text(root)
                if text is None:
                    reason = "rule_format_unsupported"
                    return None
                tables = [_text_baggage_rows(text, city_from, city_to)]
            rules, failure = _parse_checked_rules(tables, city_from, city_to)
            after = popup.current()
            if after and (after["key"], after["revision"]) == (root["key"], root["revision"]):
                reason = failure
                legs.clear()
                legs.update(rules)
                return len(legs) == 2
            reason = "popup_ownership_unconfirmed"
            return None

        started = time.monotonic()
        try:
            popup.wait.until(read_table, RULE_SECONDS)
            return reason
        finally:
            trace.note(rule_wait_ms=int((time.monotonic() - started) * 1000))


def _inspect_pair(page, itinerary, flights, tax_display, links, popup, diagnostics, *, departures=("", "")):
    from core import collection_trace as trace

    origin, destination, depart, back, city_from, city_to, url = itinerary
    outward, inward = flights
    candidates = [(link, _fare_text(link)) for link in links.element_handles()]
    diagnostics["fare_cards_seen"] += len(candidates)
    trace.note(fare_rows=len(candidates), candidates=len(candidates))
    for link, text in candidates:
        price = _fare_price(text, tax_display)
        if price is None:
            diagnostics["fare_cards_price_unverified"] += 1
            trace.coverage_gap("fare_price_not_verified")
            trace.event("read_fare_prices", "unverified", "fare_price_not_verified",
                        flight_no=outward, return_flight_no=inward)
            continue
        legs = {}
        trace.step("read_checked_baggage", flight_no=outward, return_flight_no=inward,
                   price_cny=price)
        reached_deadline = not popup.wait.remaining_ms()
        interruption = None
        reason = None
        timed_out = False
        if not reached_deadline:
            try:
                diagnostics["baggage_hovers"] += 1
                reason = _read_fare_rules(popup, link, text, city_from, city_to, legs)
            except BrowserTimeout:
                timed_out = True
            except FetchFailure as error:
                interruption = error
            except BrowserError as error:
                reason = fare_control_issue(error)
                if reason:
                    legs.clear()
                else:
                    interruption = browser_failure(error)
        if reached_deadline:
            trace.issue("timeout", "detail_deadline")
        elif interruption:
            evidence = str(interruption)
            trace.issue(interruption.status, evidence if evidence in {
                "fliggy_desktop_verification_required", "fliggy_desktop_access_denied",
                "fliggy_desktop_login_required", "fliggy_desktop_round_trip_page_not_matched",
                "fliggy_desktop_target_closed", "fliggy_desktop_context_changed",
                "fliggy_desktop_browser_error",
            } else None)
        elif timed_out:
            trace.issue("timeout", "rule_read_timeout", interrupts=False)
        elif reason:
            trace.issue("unverified", reason, interrupts=False)
        trace.baggage_observation(legs)
        trace.count("fares_scanned")
        diagnostic = {"flight_no": outward, "return_flight_no": inward, "price_cny": price,
                      "baggage_directions_read": sorted(legs), "baggage_issue": reason}
        diagnostics["fare_cards"].append(diagnostic)
        yield RoundTripQuote(
            "fliggy", origin, destination, depart, price, flight_no=outward,
            return_date=back, return_flight_no=inward, source_url=url,
            depart_time=departures[0], return_depart_time=departures[1],
            price_basis="fliggy_selected_round_trip_tax",
            baggage_offer={"cabin": "economy", "itinerary_confirmed": True,
                           "tax_inclusive_ticket_confirmed": True, **legs},
        )
        if interruption:
            raise interruption


def read_fare_details(page, itinerary, diagnostics, *, access=None, retained=None):
    """Inspect up to eight flight pairs by navigating visible flight controls."""
    from core import collection_trace as trace

    _, _, depart, back, _, _, url = itinerary
    manual_wait = 0

    def clock():
        return time.monotonic() - manual_wait

    def check(timeout=3500):
        nonlocal manual_wait
        if access is None:
            check_access(page, url, timeout=timeout)
        else:
            manual_wait += access(timeout)

    deadline = clock() + 120
    popup = FarePopup(page, DetailWait(page, deadline, check, clock=clock), "fliggy")
    diagnostics.update(fare_cards_seen=0, fare_cards_price_unverified=0,
                       baggage_hovers=0, fare_cards=[], pairs_scanned=[])

    def wait(read, seconds=12):
        end = min(deadline, clock() + seconds)
        while True:
            trace.page_location(page)
            check()
            if value := read():
                return value
            if clock() >= end:
                return None
            page.wait_for_timeout(200)

    visible = page.locator(":visible")
    choose_out = page.get_by_role("button", name="选为去程", exact=True).and_(visible)
    choose_in = page.get_by_role("button", name="选为返程", exact=True).and_(visible)
    reselect_out = page.get_by_text("重选去程航班", exact=True).and_(visible)
    reselect_in = page.get_by_text("重选返程航班", exact=True).and_(visible)
    tax = page.get_by_text("含税价格", exact=True).and_(visible)
    rules = page.get_by_text(RULE_LINK).and_(visible)
    trace.step("list_parse")
    trace.page_location(page)
    if wait(lambda: choose_out.count()):
        if tax.count() == 1:
            tax.click(timeout=3500)
    outbounds = wait(lambda: _flight_options(page, choose_out))
    trace.note(candidates=len(outbounds or ()), planned_candidates=min(len(outbounds or ()), 4))
    trace.plan_count("outbounds_targeted", min(len(outbounds or ()), 4))
    if not outbounds:
        trace.issue("unverified", "fliggy_outbound_cards_unavailable")
        raise FetchFailure("unverified", "fliggy_outbound_cards_unavailable")

    def ordered(options):
        return sorted(options, key=lambda number: (options[number][1] is None, options[number][1] or 0,
                                                   departure_preference(options[number][2])))

    detailed = [] if retained is None else retained
    for index, outward in enumerate(ordered(outbounds)[:4]):
        trace.step("select_outbound", flight_no=outward)
        if clock() >= deadline:
            trace.issue("timeout", "detail_deadline")
            break
        try:
            if index:
                if reselect_out.count() != 1:
                    trace.issue("unverified", "outbound_reselect_unavailable")
                    break
                reselect_out.click(timeout=3500)
            out = wait(lambda: _flight_options(page, choose_out).get(outward))
            if out is None:
                trace.issue("unverified", "outbound_card_not_matched")
                continue
            out[0].get_by_role("button", name="选为去程", exact=True).click(timeout=3500)
            if not wait(lambda: _selected_direction(reselect_out, outward, depart, "重选返程航班")):
                trace.issue("unverified", "outbound_selection_not_confirmed")
                break
            trace.count("outbounds_selected")
            trace.step("select_return", flight_no=outward)
            inbounds = wait(lambda: _flight_options(page, choose_in))
            trace.note(candidates=len(inbounds or ()), planned_candidates=min(len(inbounds or ()), 2))
            trace.plan_count("pairs_targeted", min(len(inbounds or ()), 2))
            if not inbounds:
                trace.issue("unverified", "return_cards_not_found")
                continue
            for position, inward in enumerate(ordered(inbounds)[:2]):
                pair = {"flight_no": outward, "return_flight_no": inward}
                trace.step("select_return", **pair)
                if clock() >= deadline:
                    trace.issue("timeout", "detail_deadline")
                    break
                if position:
                    if reselect_in.count() != 1:
                        trace.issue("unverified", "return_reselect_unavailable")
                        break
                    reselect_in.click(timeout=3500)
                    if not wait(lambda: rules.count() == 0):
                        trace.issue("unverified", "previous_fare_panel_not_closed")
                        break
                trace.count("pairs_attempted")
                match = wait(lambda: _flight_options(page, choose_in).get(inward))
                if match is None:
                    trace.issue("unverified", "return_card_not_matched")
                    continue
                match[0].get_by_role("button", name="选为返程", exact=True).click(timeout=3500)
                trace.step("expand_fares", **pair)
                if not wait(lambda: _selected_direction(reselect_in, inward, back, "重选去程航班")
                            and rules.count()):
                    trace.issue("unverified", "fare_panel_unavailable")
                    continue
                diagnostics["pairs_scanned"].append([outward, inward])
                trace.count("pairs_scanned")
                detailed.extend(_inspect_pair(page, itinerary, (outward, inward), match[1] is not None,
                                               rules, popup, diagnostics, departures=(out[2], match[2])))
        except BrowserTimeout:
            trace.issue("timeout", "pair_timeout")
            diagnostics["pair_timeouts"] = diagnostics.get("pair_timeouts", 0) + 1
        except FetchFailure as failure:
            trace.issue(failure.status)
            failure.prices = detailed
            raise
    if not detailed:
        raise FetchFailure("unverified", "fliggy_round_trip_fare_cards_unavailable")
    trace.complete()
    return detailed
