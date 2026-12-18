"""Verified Ctrip desktop one-way fares, using the existing PC session and access checks."""

import json
import math
import re
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from core import collection_trace as trace
from core.collection import FetchFailure
from core.flight_ranking import departure_preference
from core.models import OneWayQuote

from .ctrip_fare_details import _priced_rows
from .ctrip_multi_city_fares import ACTION_SELECTOR, _fare_rows, _flight_cards, _list_offer, _matching_schedule
from .ctrip_pc_access import check_access, pc_browser_with_preflight, validate_city_pair
from .fare_popups import DetailWait


PRICE_LABEL = "含税价"
ACTION = "订票"
SCROLL_LIMIT = 8
FLIGHT_LIMIT = 30
DETAIL_SECONDS = 90
EXPLICIT_EMPTY = re.compile(r"^(?:暂无|没有|未找到)(?:符合条件的|可售的?|可用的?)?(?:航班|机票)[。！!]?$", re.M)


def build_url(origin, destination, depart):
    validate_city_pair(origin, destination)
    query = urlencode({"depdate": depart, "cabin": "y_s", "adult": 1, "child": 0,
                       "infant": 0, "containstax": 1})
    return f"https://flights.ctrip.com/online/list/oneway-{origin.lower()}-{destination.lower()}?{query}"


def _matches_search(actual, expected):
    left, right = urlsplit(actual), urlsplit(expected)
    return ((left.scheme, left.netloc, left.path.rstrip("/")) == (right.scheme, right.netloc, right.path)
            and parse_qs(left.query).get("depdate") == parse_qs(right.query)["depdate"])


def _offers(page):
    rows = _flight_cards(page).all_inner_texts()
    offers = []
    for text in rows:
        if offer := _list_offer(text, ACTION, PRICE_LABEL):
            offers.append(offer)
    return offers


def _reveal(page, wait):
    cards = _flight_cards(page)
    for attempt in range(SCROLL_LIMIT + 1):
        count = cards.count()
        if not count or not wait.remaining_ms():
            break
        if attempt == SCROLL_LIMIT:
            trace.coverage_gap("one_way_card_loading_limit")
            break
        cards.last.scroll_into_view_if_needed(timeout=wait.timeout())
        if not wait.until(lambda: cards.count() > count, 2.5):
            break
    offers = _offers(page)
    if len(offers) < cards.count():
        trace.coverage_gap("one_way_some_cards_unidentified")
    return offers


def _matched_card(page, leg):
    card = _matching_schedule(_flight_cards(page), leg)
    for number in leg.flight_no.split("/"):
        card = card.filter(has_text=re.compile(rf"\b{re.escape(number)}\b"))
    if card.count() != 1:
        return None
    control = card.locator(ACTION_SELECTOR + ":visible")
    if control.count() != 1:
        return None
    observed = control.evaluate("""node => node.tagName === 'BUTTON' &&
        node.closest('.flight-box')?.innerText""")
    offer = _list_offer(observed, ACTION, PRICE_LABEL) if observed else None
    return (card, control) if offer and offer[1] == leg else None


def _fare_price(page, wait, leg):
    active = _matched_card(page, leg)
    if active is None:
        shell = _matching_schedule(_flight_cards(page), leg)
        if shell.count() == 1:
            shell.evaluate("node => node.scrollIntoView({block:'center'})", timeout=wait.timeout())
            active = wait.until(lambda: _matched_card(page, leg), 3)
    if active is None:
        trace.coverage_gap("one_way_flight_not_matched")
        return None
    card, control = active
    try:
        if _fare_rows(card) is None:
            control.click(timeout=wait.timeout())

        def priced():
            rows = _fare_rows(card)
            if rows is not None:
                return [(price, text) for price, text in _priced_rows(rows)
                        if text.strip().startswith("经济舱") and math.isfinite(price) and price > 0]
            return None

        prices = wait.until(priced, 8)
        if prices:
            return min(price for price, _ in prices)
    except BrowserTimeout:
        trace.coverage_gap("one_way_fare_panel_timeout")
        return None
    trace.coverage_gap("one_way_fare_price_missing")
    return None


def fetch_one_way(crawler, origin, destination, depart):
    url = build_url(origin, destination, depart)
    trace.plan("ctrip_one_way_details", searches=1, flight_limit=FLIGHT_LIMIT)
    quotes = []
    try:
        with pc_browser_with_preflight(crawler) as ctx:
            page = crawler.new_page(ctx)
            trace.step("search_navigation", url=url)
            trace.count("searches")
            response = page.goto(url, wait_until="domcontentloaded", timeout=crawler.timeout_ms)
            status = response.status if response else None
            trace.response(response, url)
            check_access("", page.url, status, "one_way")
            if status is not None and status >= 400:
                raise FetchFailure("error", f"one_way_http_{status}")
            body = ""

            def access(timeout):
                nonlocal body
                body = page.inner_text("body", timeout=timeout)
                check_access(body, page.url, status, "one_way")
                if not _matches_search(page.url, url):
                    raise FetchFailure("unverified", "one_way_wrong_search_context")
                if not quotes and EXPLICIT_EMPTY.search(body):
                    trace.complete()
                    raise FetchFailure("empty", "explicit_no_available_one_way")

            trace.step("list_parse", url=url)
            wait = DetailWait(page, monotonic() + crawler.timeout_ms / 1000 + DETAIL_SECONDS, access)
            if not wait.until(lambda: _offers(page), crawler.timeout_ms / 1000):
                raise FetchFailure("unverified", "one_way_flight_cards_missing")
            offers = _reveal(page, wait)
            # The list price orders the verification work. The reported price always comes from a fare row.
            ordered = sorted(offers, key=lambda item: (item[0], departure_preference(item[1].depart_time)))
            candidates = list(dict.fromkeys(leg for _, leg in ordered))
            trace.count("one_way_flights_discovered", len(candidates))
            if len(candidates) > FLIGHT_LIMIT:
                trace.coverage_gap("one_way_flight_limit")
            for leg in candidates[:FLIGHT_LIMIT]:
                if not wait.remaining_ms():
                    raise FetchFailure("timeout", "one_way_detail_deadline")
                access(wait.timeout())
                trace.step("read_fare_prices", flight_no=leg.flight_no)
                price = _fare_price(page, wait, leg)
                if price is not None:
                    trace.count("one_way_fares_verified")
                    quotes.append(OneWayQuote(
                        "ctrip", origin, destination, depart, price,
                        airline=leg.airline, flight_no=leg.flight_no,
                        depart_time=leg.depart_time, arrive_time=leg.arrive_time,
                        source_url=url, extra=json.dumps({"price_basis": "selected_one_way_tax",
                                                          "currency": "CNY", "source_url": url}),
                    ))
            if quotes:
                trace.complete()
                return quotes
            raise FetchFailure("unverified", "one_way_no_verified_fare")
    except FetchFailure as error:
        raise FetchFailure(error.status, str(error), prices=quotes) from error
    except BrowserTimeout as error:
        raise FetchFailure("timeout", "one_way_browser_timeout", prices=quotes) from error
    except BrowserError as error:
        raise FetchFailure("error", "one_way_browser_error", prices=quotes) from error
