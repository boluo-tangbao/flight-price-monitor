"""Ctrip PC multi-city total, adapted from dengmeiluan/ticket-monitoring (Apache-2.0)."""

import math
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from core import collection_trace as trace
from core.collection import FetchFailure
from core.flight_ranking import TOP_FARES
from core.models import MultiCityLeg, MultiCityQuote

from .ctrip_pc_access import check_access, pc_browser_with_preflight, validate_city_pair


CARD_TITLE = "多程超低价"
TOTAL_LABEL = "多程含税价"
PRICE = re.compile(r"[¥￥]\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?")
FLIGHT = re.compile(r"([A-Z0-9]{2}\d{2,4})(?:\s+.+)?")
LOCAL_TIME = re.compile(r"(\d{1,2})月(\d{1,2})日\s+((?:[01]\d|2[0-3]):[0-5]\d)")
EXPLICIT_EMPTY = re.compile(r"暂无可售(?:的)?(?:多程|组合)|没有可售(?:的)?(?:多程|组合)")


def build_url(segments):
    for segment in segments:
        validate_city_pair(segment.origin, segment.destination)
    codes = "-".join(f"{s.origin.lower()}-{s.destination.lower()}" for s in segments)
    params = urlencode({"depdate": "_".join(s.date for s in segments), "cabin": "y_s",
                        "adult": 1, "child": 0, "infant": 0})
    return f"https://flights.ctrip.com/online/list/multi-{codes}?{params}"


def _matches_search(actual_url, expected_url):
    actual, expected = urlsplit(actual_url), urlsplit(expected_url)
    return ((actual.scheme, actual.netloc, actual.path.rstrip("/"))
            == (expected.scheme, expected.netloc, expected.path)
            and parse_qs(actual.query).get("depdate") == parse_qs(expected.query)["depdate"])


def _parse_legs(lines, segments):
    candidates = []
    for index, line in enumerate(lines[:-5]):
        if line not in {"1", "2", "3", "4"}:
            continue
        flight = FLIGHT.fullmatch(lines[index + 2])
        if not flight:
            continue
        departure = LOCAL_TIME.fullmatch(lines[index + 3])
        arrival = LOCAL_TIME.fullmatch(lines[index + 5])
        candidates.append((line, flight[1], lines[index + 1], departure, arrival))
    if len(candidates) != len(segments):
        return None
    legs = []
    for number, (segment, candidate) in enumerate(zip(segments, candidates), 1):
        label, flight, airline, departure, arrival = candidate
        month, day = map(int, segment.date.split("-")[1:])
        if (label != str(number) or not departure or not arrival
                or (int(departure[1]), int(departure[2])) != (month, day)):
            return None
        legs.append(MultiCityLeg(flight, airline, departure[3], arrival[3]))
    return tuple(legs)


def parse_quote(body, segments, url):
    """Read the first multi-city card only, keeping prices tied to the full itinerary."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if CARD_TITLE not in lines:
        return None
    start = lines.index(CARD_TITLE) + 1
    end = min(len(lines), start + 120)
    if CARD_TITLE in lines[start:end]:
        end = lines.index(CARD_TITLE, start, end)
    for index in range(start, end - 1):
        if lines[index + 1] != TOTAL_LABEL:
            continue
        price_match = PRICE.fullmatch(lines[index])
        if not price_match:
            return None
        price = float(lines[index][1:].strip().replace(",", ""))
        if not math.isfinite(price) or price <= 0:
            return None
        legs = _parse_legs(lines[start:index], segments)
        if legs:
            return MultiCityQuote("ctrip", price, url, legs)
        return None
    return None


def fetch_multi_city(crawler, segments, *, checked_baggage=False, hints=()):
    verify_fares = checked_baggage and len(segments) == 2
    trace.plan("ctrip_multi_city", searches=1, segments=len(segments), offers=1)
    url = build_url(segments)
    with pc_browser_with_preflight(crawler) as context:
        page = crawler.new_page(context)

        def navigate(timeout):
            trace.count("searches")
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            status = response.status if response else None
            trace.response(response, url)
            check_access("", page.url, status, "multi_city")
            if status is not None and status >= 400:
                raise FetchFailure("error", f"multi_city_http_{status}")
            return status

        trace.step("search_navigation", url=url)
        status = navigate(crawler.timeout_ms)

        trace.step("list_parse", url=url)
        deadline = time.monotonic() + crawler.timeout_ms / 1000
        while True:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            try:
                body = page.inner_text("body", timeout=remaining_ms)
            except BrowserTimeout as error:
                raise FetchFailure("timeout", "multi_city_list_read_timeout") from error
            check_access(body, page.url, status, "multi_city")
            if not _matches_search(page.url, url):
                raise FetchFailure("unverified", "multi_city_wrong_search_context")
            quote = parse_quote(body, segments, url)
            if quote:
                trace.count("list_candidates")
            if verify_fares and (quote or ("选为第1程" in body and TOTAL_LABEL in body)):
                from .ctrip_multi_city_fares import read_fares

                trace.plan_count("ranked_baggage_fares", TOP_FARES)
                if not quote:
                    trace.count("fare_scan_started_without_headline")

                def check_context(timeout):
                    content = page.inner_text("body", timeout=timeout)
                    check_access(content, page.url, None, "multi_city_fares")
                    if not _matches_search(page.url, url):
                        raise FetchFailure("unverified", "multi_city_wrong_search_context")
                    return content

                return read_fares(page, segments, url, check_context, base=quote, hints=hints,
                                  logger=crawler.logger, reopen=navigate)
            if quote:
                trace.complete()
                return [quote]
            if EXPLICIT_EMPTY.search(body):
                trace.complete()
                raise FetchFailure("empty", "explicit_no_available_multi_city")
            if time.monotonic() >= deadline:
                trace.issue("unverified", "multi_city_total_unverified")
                raise FetchFailure("unverified", "multi_city_total_unverified")
            page.wait_for_timeout(min(500, max(1, int((deadline - time.monotonic()) * 1000))))
