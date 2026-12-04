"""Tongcheng international round-trip validation via the normal desktop results page.

The entry URL and response field mapping are adapted from dengmeiluan/ticket-monitoring
(Apache-2.0, commit 5cfa6723f072dffb603724a23b7a2e13cf82c5d1).
"""
from contextlib import contextmanager
from datetime import date
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Error as BrowserError

from core.collection import FetchFailure
from core import collection_trace as trace
from core.models import RoundTripQuote
from .tongcheng_diagnostics import (BUSINESS_CODES, VERIFICATION_PATH, VERIFICATION_REQUIRED,
                                    is_list_verification, verification_location)


ROUTE = ("SHA", "OSA")
RESULT_HOSTS = {"www.ly.com", "tiflight.ly.com", "m.ly.com", "ly.com"}
NAVIGATION_HOSTS = RESULT_HOSTS | {"passport.ly.com", "login.ly.com"}


def navigation_summary(current, original):
    """Classify navigation without exporting URL parameters or unknown paths."""
    actual, expected = map(urlsplit, (current, original))
    para = parse_qs(actual.query).get("para")
    known_host = actual.hostname in NAVIGATION_HOSTS
    if actual.path in ("/", "/iflight/book1.html") and known_host:
        path = actual.path
    elif known_host and is_list_verification(current):
        path = VERIFICATION_PATH
    elif known_host and (actual.hostname in ("passport.ly.com", "login.ly.com")
                         or actual.path.lower().startswith(("/login", "/pass", "/member/"))):
        path = "login_related"
    elif known_host and actual.path.startswith("/iflight/"):
        path = "other_iflight_page"
    else:
        path = "other"
    return {"host": actual.hostname if known_host else "other_or_blank", "path": path,
            "search_parameter": ("missing" if para is None else "matching" if
                                 para == parse_qs(expected.query).get("para") else "different"),
            "same_search_location": ((actual.scheme, actual.netloc, actual.path) ==
                                     (expected.scheme, expected.netloc, expected.path))}


def cloud_report_diagnostics(diagnostics):
    keys = ("browser_mode", "auth_cookie_in_search_context", "document_trail", "final_destination",
            "page_http_status", "list_outcome", "list_response_count", "list_http_statuses",
            "list_payload_count", "list_business_codes", "offer_rows_seen", "matched_offer_rows",
            "unrecognized_list_host_count", "search_document_requests", "detail_stage", "detail_status",
            "browser_config", "list_network_evidence", "network_error_categories", "script_error_categories",
            "navigation_trail", "list_verification_count", "list_verification_outcome",
            "verification_observations", "verification_outcome", "verification_window")
    return {key: diagnostics[key] for key in keys if key in diagnostics}


def search_url(origin, destination, depart, back):
    if (origin, destination) != ROUTE:
        raise FetchFailure("unsupported", "tongcheng_pilot_only_sha_osa")
    if date.fromisoformat(back) <= date.fromisoformat(depart):
        raise ValueError("Return date must follow departure date")
    params = {"para": f"{origin}*{destination}*{depart}*{back}*RT*1_0_0*Y|S|C|F",
              "departureCity": "上海", "departureCityIsInter": 0,
              "departAirport": "", "departAirportCode": "", "arrivalCity": "大阪",
              "arrivalCityIsInter": 1, "arriveAirport": "", "arriveAirportCode": "", "advanced": "false"}
    return "https://www.ly.com/iflight/book1.html?" + urlencode(params, safe="*|")


def payload_quotes(payload, origin, destination, depart, back, url):
    data = payload.get("data") if isinstance(payload, dict) else None
    entries = data.get("res") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    prices = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pair = str(entry.get("lng") or "").split("|")
        if len(pair) != 2:
            continue
        legs = [re.fullmatch(r"([A-Z0-9]{2}\d{1,4})_(\d{8})", leg) for leg in pair]
        if not all(legs) or (legs[0][2], legs[1][2]) != (depart.replace("-", ""), back.replace("-", "")):
            continue
        try:
            raw = entry["tp"]
            if isinstance(raw, bool):
                continue
            price = float(raw)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if not 100 <= price <= 200000:
            continue
        prices.append(RoundTripQuote("tongcheng", origin, destination, depart, price,
                      flight_no=legs[0][1], return_date=back, return_flight_no=legs[1][1],
                      price_basis="tongcheng_listed_round_trip_tax", source_url=url,
                      extra=json.dumps({"cabin_verified": False, "final_fare_verified": False})))
    return prices


def check_access(url, text, status=None, *, check_host=True):
    from .tongcheng_upstream.challenge import classify_text
    hostname = urlsplit(url).hostname or "unknown"
    if status in (401, 403, 429):
        raise FetchFailure("login_required" if status == 401 else "blocked", f"tongcheng_http_{status}")
    signal = classify_text(text, url)
    if signal and signal.status == "login":
        raise FetchFailure("login_required", "tongcheng_login_page")
    if signal and signal.status == "blocked":
        raise FetchFailure("blocked", "tongcheng_verification_page")
    if hostname == "passport.ly.com" or re.search(r"请先登录|请登录后.{0,10}(查询|查看)|登录后.{0,10}查看机票", text):
        raise FetchFailure("login_required", "tongcheng_login_page")
    if check_host and hostname not in RESULT_HOSTS:
        raise FetchFailure("error", "tongcheng_unexpected_host")


@contextmanager
def desktop(crawler, headed=None, login=False):
    from .tongcheng_pc import TongchengDesktop
    worker = TongchengDesktop(crawler)
    crawler.tongcheng_pc_session = worker
    with worker.browser(headless=crawler.headless if headed is None else not headed,
                        save_session="login" if login else None) as ctx:
        yield ctx


def fetch_round_trip(crawler, origin, destination, depart, back):
    from .tongcheng_pc import TongchengDesktop
    details = crawler.config.get('tongcheng_round_trip_fare_details') is True
    if details:
        from .tongcheng_fare_details import INVENTORY_PAIR_LIMIT, read_fare_inventory
        trace.plan("tongcheng_fare_sample", searches=1,
                   pair_limit=1 if crawler.config.get('tongcheng_detail_pair') else INVENTORY_PAIR_LIMIT,
                   detail_deadline_seconds=150)
    else:
        trace.plan("tongcheng_list", searches=1)
    url = search_url(origin, destination, depart, back)
    crawler.round_trip_searches = 0
    diagnostics = crawler.round_trip_diagnostics = {
        "workflow": "ticket-monitoring-5cfa6723",
        "list_response_count": 0, "list_http_statuses": [],
        "unrecognized_list_host_count": 0, "list_payload_count": 0,
        "offer_rows_seen": 0, "matched_offer_rows": 0,
        "list_business_codes": [], "search_document_requests": 0,
    }
    quotes = {}
    api_status = None
    list_done = False

    def capture(response):
        nonlocal api_status, list_done
        endpoint = urlsplit(response.url)
        if not endpoint.path.rstrip("/").endswith("/miflightapi/ts/list"):
            return
        host = endpoint.hostname or ""
        if endpoint.scheme != "https" or not (host == "ly.com" or host.endswith(".ly.com")):
            diagnostics["unrecognized_list_host_count"] += 1
            return
        diagnostics["list_response_count"] += 1
        trace.list_response(response)
        if response.status not in diagnostics["list_http_statuses"]:
            diagnostics["list_http_statuses"].append(response.status)
        if response.status in (401, 403, 429, 444):
            api_status = response.status
            return
        if response.status != 200:
            return
        try:
            body = response.text()
            payload = body if is_list_verification(body) else json.loads(body)
        except (BrowserError, ValueError):
            trace.event("list_parse", "parse_error", "invalid_list_json")
            return
        if is_list_verification(payload):
            list_done = False
            worker.note_list_verification(verification_location(payload, response.url))
            return
        if not worker.list_response_matches_search(response):
            return
        diagnostics["list_payload_count"] += 1
        # Record only allowlisted numeric business states, never raw messages.
        code = payload.get("code") if isinstance(payload, dict) else None
        if str(code) in BUSINESS_CODES:
            safe_code = int(code)
            trace.event("list_parse", business_code=safe_code)
            if safe_code not in diagnostics["list_business_codes"]:
                diagnostics["list_business_codes"].append(safe_code)
            if safe_code in (401, 403, 429, 444):
                api_status = safe_code
                return
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            trace.event("list_parse", "parse_error", "list_payload_data_missing")
            return
        list_done = list_done or data.get("done") == 1
        rows = data.get("res")
        if isinstance(rows, list):
            diagnostics["offer_rows_seen"] += len(rows)
        parsed = payload_quotes(payload, origin, destination, depart, back, url)
        if parsed or (data.get("done") == 1 and rows == []):
            worker.note_list_progress(response)
        trace.event("list_parse", candidates=len(rows) if isinstance(rows, list) else 0,
                    matched_rows=len(parsed), list_done=list_done)
        diagnostics["matched_offer_rows"] += len(parsed)
        for quote in parsed:
            key = (quote.flight_no, quote.return_flight_no)
            if key not in quotes or quote.price < quotes[key].price:
                quotes[key] = quote

    def list_progress():
        return len(quotes), list_done

    worker = TongchengDesktop(crawler, diagnostics)
    worker.expected_search_url = url
    if details:
        def detail_reader(page):
            fallback = list(quotes.values())
            if worker.pending_list_verification:
                raise FetchFailure("blocked", VERIFICATION_REQUIRED, prices=fallback[:3])
            if not fallback and diagnostics["list_http_statuses"] == [406]:
                trace.issue("error", "tongcheng_list_http_406")
                raise FetchFailure("error", "tongcheng_list_http_406")

            def check_detail_access(current_url, text, status=None):
                check_access(current_url, text, status or diagnostics.get('page_http_status'))
                check_access(current_url, text, api_status)
                if api_status == 444:
                    raise FetchFailure('blocked', 'tongcheng_list_request_rejected_444')

            try:
                return read_fare_inventory(
                    page, (origin, destination, depart, back, url), fallback, check_detail_access, diagnostics,
                    preferred_pair=crawler.config.get('tongcheng_detail_pair'),
                    current_quotes=lambda: list(quotes.values()),
                    verification_checkpoint=lambda ready=None: worker.check_verification(page, ready=ready))
            except FetchFailure as error:
                if error.status in ('blocked', 'timeout', 'login_required'):
                    trace.issue(error.status)
                    if not error.prices:
                        error.prices = list(quotes.values())
                diagnostics.setdefault('detail_status', error.status)
                error.prices = sorted(error.prices, key=lambda q: (
                    q.price_basis != "selected_round_trip_tax", q.price))[:3]
                raise
            except BrowserError as error:
                try:
                    worker.check_verification(page)
                except FetchFailure as verification:
                    verification.prices = sorted(quotes.values(), key=lambda q: q.price)[:3]
                    raise
                status = 'timeout' if 'timeout' in type(error).__name__.lower() else 'error'
                diagnostics['detail_status'] = status
                raise FetchFailure(status, 'tongcheng_detail_' + diagnostics.get('detail_stage', 'unknown'),
                                   prices=sorted(fallback, key=lambda q: q.price)[:3])
        worker.detail_reader = detail_reader
    try:
        # Execute the upstream international RT branch, including its desktop
        # browser, navigation challenge handler and response completion loop.
        worker._fetch_intl_rt(origin, destination, depart, back, capture=capture, list_progress=list_progress)
    except FetchFailure as failure:
        if not failure.prices:
            failure.prices = sorted(quotes.values(), key=lambda quote: quote.price)[:3]
        raise
    finally:
        crawler.round_trip_searches = diagnostics["search_document_requests"]
        trace.count("searches", crawler.round_trip_searches)
        trace.count("list_responses", diagnostics["list_response_count"])
        trace.count("list_candidates", len(quotes))
    listed = sorted(quotes.values(), key=lambda quote: quote.price)[:3]
    if worker.pending_list_verification:
        trace.issue("blocked", VERIFICATION_REQUIRED)
        raise FetchFailure("blocked", VERIFICATION_REQUIRED, prices=listed)
    try:
        if api_status in (401, 403, 429):
            check_access(url, "", api_status)
        check_access(url, "", diagnostics.get("page_http_status"))
    except FetchFailure as failure:
        failure.prices = getattr(worker, "detail_quotes", None) or listed
        raise
    if api_status == 444:
        raise FetchFailure("error", "tongcheng_list_request_rejected_444", prices=listed)
    if worker.last_outcome == "login":
        raise FetchFailure("login_required", "tongcheng_login_page")
    if worker.last_outcome == "blocked":
        raise FetchFailure("blocked", "tongcheng_verification_page", prices=listed)
    if worker.last_outcome == "timeout":
        raise FetchFailure("timeout", "tongcheng_navigation_timeout", prices=listed)
    if hasattr(worker, 'detail_quotes'):
        if quotes and not list_done:
            trace.event("list_parse", "unverified", "list_completion_signal_missing",
                        valid_quotes=len(quotes), list_done=False)
            trace.coverage_gap("list_completion_signal_missing")
        if crawler.config.get("tongcheng_keep_list_quotes") is True:
            detailed = {(quote.flight_no, quote.return_flight_no, quote.price)
                        for quote in worker.detail_quotes}
            listed = sorted((quote for quote in quotes.values()
                             if (quote.flight_no, quote.return_flight_no, quote.price) not in detailed),
                            key=lambda quote: quote.price)[:3]
            return worker.detail_quotes + listed
        return worker.detail_quotes
    if quotes:
        if not list_done:
            trace.issue("unverified", "list_completion_signal_missing")
        trace.complete()
        return listed
    if diagnostics["list_http_statuses"] == [406]:
        trace.issue("error", "tongcheng_list_http_406")
        raise FetchFailure("error", "tongcheng_list_http_406")
    if worker.last_outcome == "empty":
        trace.complete()
        raise FetchFailure("empty", "tongcheng_explicit_no_flights")
    if not diagnostics["list_response_count"]:
        raise FetchFailure("parse_error", "tongcheng_no_list_response")
    if not diagnostics["list_payload_count"]:
        raise FetchFailure("parse_error", "tongcheng_list_response_not_usable")
    if not diagnostics["offer_rows_seen"]:
        raise FetchFailure("parse_error", "tongcheng_list_no_offer_rows")
    raise FetchFailure("parse_error", "tongcheng_offer_rows_failed_price_or_date_validation")
