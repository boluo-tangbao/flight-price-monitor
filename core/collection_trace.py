"""Bounded evidence from observations the crawler already made."""
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import json
import re
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from .baggage import _confirmed_allowance, _no_free_baggage


ACTIVE = ContextVar("collection_trace", default=None)
MAX_EVENTS = 96
MAX_TRACE_BYTES = 24 * 1024
RUN_ID = re.compile(r"(?:[0-9]{1,20}-[0-9]{1,6}|[0-9a-f]{32})")
HOSTS = {
    "flights.ctrip.com", "passport.ctrip.com", "www.ly.com", "ly.com",
    "tiflight.ly.com", "m.ly.com", "passport.ly.com", "login.ly.com",
    "r.fliggy.com", "sijipiao.fliggy.com", "login.taobao.com", "login.fliggy.com",
}
PATHS = {"/", "/iflight/book1.html", "/miflightapi/ts/list", "/antispider_v2/as/capshow",
         "/ie/flight_search_result.htm", "/cheapestCalendar/pc"}
NUMBER_FIELDS = {
    "candidates", "scanned", "valid_quotes", "fare_rows", "price_cny",
    "http_status", "responses", "payloads", "matched_rows", "body_lines",
    "outbound_buttons", "tax_labels", "fare_limit", "planned_candidates",
    "popup_close_ms", "popup_open_ms", "rule_wait_ms", "tab_wait_ms",
    "matching_fare_rows", "visible_rule_controls", "popup_surfaces", "popup_retries",
    "content_length", "retry_after",
}
RULE_FIELDS = {"outbound_rule", "inbound_rule"}
WIRE_ENUMS = {
    "fare_control_match": {"row_missing", "rows_ambiguous", "control_missing", "controls_ambiguous",
                           "owner_changed", "exact", "refreshed", "return_panel_missing"},
    "method": {"GET", "POST", "HEAD", "OPTIONS", "other"},
    "resource_type": {"document", "xhr", "fetch", "script", "other"},
    "content_type": {"application/json", "text/html", "text/plain", "application/octet-stream",
                     "text/javascript", "application/javascript", "application/problem+json",
                     "other_or_missing"},
    "body_category": {"body_not_inspected", "body_unavailable", "empty", "html_error", "login_html",
                      "verification_html", "invalid_json", "unexpected_json", "business_rejection_json",
                      "unrecognized_body"},
    "body_inspection_limit": {"encoded_body", "size_unknown", "size_limit"},
    "search_parameter": {"matching", "different", "missing"},
}


def safe_location(url):
    try:
        location = urlsplit(url[:4096])
        hostname = location.hostname
    except (ValueError, TypeError, AttributeError):
        return {"host": "other_or_blank", "path": "other"}
    host = hostname if hostname in HOSTS else "other_or_blank"
    path = location.path
    if host == "other_or_blank":
        path = "other"
    elif host == "flights.ctrip.com" and re.fullmatch(r"/online/list/round-[a-z]{3}-[a-z]{3}", path):
        path = "round_trip_search"
    elif host == "flights.ctrip.com" and re.fullmatch(r"/online/list/oneway-[a-z]{3}-[a-z]{3}", path):
        path = "one_way_search"
    elif host == "flights.ctrip.com" and re.fullmatch(r"/online/list/multi-(?:[a-z]{3}-){3,7}[a-z]{3}", path):
        path = "multi_city_search"
    elif path not in PATHS:
        path = "other"
    return {"host": host, "path": path}


def safe_public_url(url):
    try:
        location = safe_location(url)
        if location["host"] == "other_or_blank":
            return ""
        path = location["path"]
        if path in ("round_trip_search", "multi_city_search", "one_way_search"):
            path = urlsplit(url).path
        return f"https://{location['host']}{path if path.startswith('/') else '/'}"
    except (ValueError, TypeError, AttributeError):
        return ""


def _rule(item):
    if not isinstance(item, dict):
        return {"result": "unverified"}
    if _no_free_baggage(item):
        return {"result": "no_free", "rule_text": "无免费托运"}
    if _confirmed_allowance(item) is None:
        return {"result": "unverified"}
    allowed = {"result": "confirmed"}
    for key in ("pieces", "weight_kg", "additional_fee_cny"):
        value = item.get(key)
        if type(value) in (int, float) and 0 <= value <= 1000000:
            allowed[key] = value
    if item.get("weight_basis") in ("per_piece", "total", "unspecified"):
        allowed["weight_basis"] = item["weight_basis"]
    return allowed


def _fields(values):
    safe = {}
    for key, value in values.items():
        if key in NUMBER_FIELDS and type(value) in (int, float) and 0 <= value <= 10**8:
            safe[key] = value
        elif key in ("flight_no", "return_flight_no") and isinstance(value, str):
            if re.fullmatch(r"(?:[A-Z][A-Z0-9]|[0-9][A-Z])[0-9]{1,4}", value):
                safe[key] = value
        elif key == "url" and isinstance(value, str):
            safe["location"] = safe_location(value)
        elif key in RULE_FIELDS:
            safe[key] = _rule(value)
        elif key == "business_code" and str(value) in {"0", "200", "401", "403", "429", "444", "REFUSED"}:
            safe[key] = value
        elif key == "response_type" and isinstance(value, str):
            mime = value.partition(";")[0].strip().lower()
            safe[key] = mime if mime in {
                "application/json", "text/html", "text/plain", "application/javascript",
                "text/javascript", "application/octet-stream",
            } else "other_or_missing"
        elif key in ("list_done", "cookie_readiness_observed", "return_heading_visible") and type(value) is bool:
            safe[key] = value
        elif key == "popup_binding" and value in ("control_reference", "fare_container", "closed_then_opened"):
            safe[key] = value
        elif key in WIRE_ENUMS and isinstance(value, str) and value in WIRE_ENUMS[key]:
            safe[key] = value
        elif key == "auth_cookie_names_sent":
            if value is None or isinstance(value, list):
                safe[key] = (None if value is None else
                             [name for name in ("memberIdNew", "cnUser") if name in value])
    return safe


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class CollectionTrace:
    def __init__(self, run_id=None):
        self.run_id = run_id if isinstance(run_id, str) and RUN_ID.fullmatch(run_id) else uuid4().hex
        self.trace_id = uuid4().hex
        self.events = []
        self.dropped = 0
        self.current = None
        self.started = monotonic()
        self.scope = "unknown"
        self.limits = {}
        self.actual = {}
        self.interruptions = []
        self.gaps = False
        self.finished = False

    def begin(self, name, fields):
        return {"stage": name, "started_at": _now(), "offset_ms": self.elapsed(),
                "result": "ok", **_fields(fields)}

    def elapsed(self):
        return int((monotonic() - self.started) * 1000)

    def save(self, event):
        event.update(ended_at=_now(), elapsed_ms=self.elapsed() - event["offset_ms"])
        # Keep early context and recent observations, preferentially shedding successful events.
        if len(self.events) >= MAX_EVENTS:
            index = next((i for i, old in enumerate(self.events[8:], 8)
                          if old["result"] == "ok"), 8)
            del self.events[index]
            self.dropped += 1
        self.events.append(event)

    def close(self):
        if self.current is not None:
            event, self.current = self.current, None
            self.save(event)

    def finish(self, status, valid_quotes):
        self.close()
        for name in ("summary", "termination"):
            event = self.begin(name, {"valid_quotes": valid_quotes})
            event["result"] = status
            self.save(event)
        evidence = {"run_id": self.run_id, "trace_id": self.trace_id,
                    "events": self.events, "dropped_events": self.dropped}
        while len(json.dumps(evidence, ensure_ascii=False).encode("utf-8")) > MAX_TRACE_BYTES:
            index = next((i for i, event in enumerate(self.events[8:-2], 8)
                          if event["result"] == "ok"), 8)
            del self.events[index]
            evidence["dropped_events"] += 1
        return evidence


def _observe(function):
    @wraps(function)
    def safe(*args, **kwargs):
        trace = ACTIVE.get()
        if trace is not None:
            try:
                function(trace, *args, **kwargs)
            except Exception:
                # Evidence is best-effort and cannot change quote handling.
                pass
    return safe


def bind_callback(callback):
    active_trace = ACTIVE.get()
    if active_trace is None:
        return callback

    @wraps(callback)
    def traced(*args, **kwargs):
        # Playwright dispatches response handlers in a separate greenlet.
        token = ACTIVE.set(active_trace)
        try:
            return callback(*args, **kwargs)
        finally:
            ACTIVE.reset(token)
    return traced


@_observe
def plan(trace, scope, **limits):
    trace.scope = scope
    trace.limits = limits


@_observe
def count(trace, unit, amount=1):
    trace.actual[unit] = trace.actual.get(unit, 0) + amount


@_observe
def milestone(trace, unit):
    trace.actual.setdefault(unit, trace.elapsed())


@_observe
def plan_count(trace, unit, amount):
    trace.limits[unit] = trace.limits.get(unit, 0) + amount


@_observe
def complete(trace):
    trace.finished = True


@_observe
def step(trace, name, **fields):
    trace.close()
    trace.current = trace.begin(name, fields)


@_observe
def note(trace, **fields):
    if trace.current is not None:
        trace.current.update(_fields(fields))


@_observe
def page_location(trace, page):
    note(url=page.url)


@_observe
def baggage_observation(trace, legs):
    note(outbound_rule=legs.get("outbound"), inbound_rule=legs.get("inbound"))
    if any(_rule(legs.get(direction))["result"] == "unverified"
           for direction in ("outbound", "inbound")):
        trace.gaps = True
        if trace.current is not None and trace.current["result"] == "ok":
            issue("unverified", "rules_missing", interrupts=False)


@_observe
def event(trace, name, result="ok", reason=None, **fields):
    entry = trace.begin(name, fields)
    entry["result"] = result
    if reason:
        entry["reason"] = reason
    trace.save(entry)


@_observe
def issue(trace, result, reason=None, *, interrupts=True, affects_execution=True):
    if trace.current is not None:
        trace.current["result"] = result
        if reason:
            trace.current["reason"] = reason
    if affects_execution:
        trace.gaps = True
    if interrupts:
        coverage_gap(reason or result)


@_observe
def coverage_gap(trace, reason):
    if reason not in trace.interruptions and len(trace.interruptions) < 12:
        trace.interruptions.append(reason)


def _response_fields(response, url):
    # Read cached response metadata only. Never fetch headers or a body for diagnostics.
    status = getattr(response, "status", None)
    if type(status) is not int:
        status = response.status_code
    return {"http_status": status, "url": url,
            "response_type": getattr(response, "headers", {}).get("content-type", "")}


@_observe
def response(trace, response, url):
    if response is not None:
        note(**_response_fields(response, url))


@_observe
def list_response(trace, reply):
    fields = _response_fields(reply, reply.url)
    status = fields["http_status"]
    event("list_response", "ok" if status == 200 else "http_error",
          "tongcheng_list_http_406" if status == 406 else None, **fields)


@_observe
def list_shape(trace, text, count):
    note(valid_quotes=count, body_lines=text.count("\n") + 1,
         outbound_buttons=text.count("选为去程"),
         tax_labels=text.count("往返含税价") + text.count("往返总价"))
