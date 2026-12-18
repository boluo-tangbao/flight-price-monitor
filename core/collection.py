"""Query outcomes: an unexplained empty legacy result is never evidence of no seats."""
from dataclasses import dataclass, field
import logging
import math
import time

from .baggage import checked_baggage_labels, requires_baggage_purchase
from .collection_trace import ACTIVE, CollectionTrace
from .models import OneWayQuote, RoundTripQuote


@dataclass
class FetchResult:
    status: str
    prices: list = field(default_factory=list)
    evidence: str = ""
    coverage: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict, repr=False)
    execution_gaps: bool = field(default=False, repr=False)


def valid_round_trip(quote, platform, origin, destination, depart, back):
    return (isinstance(quote, RoundTripQuote) and quote.platform == platform
            and (quote.from_city, quote.to_city, quote.depart_date, quote.return_date)
            == (origin, destination, depart, back)
            and quote.currency == "CNY" and math.isfinite(quote.price) and quote.price > 0
            and ((quote.baggage_offer or {}).get("cabin") or "economy") == "economy")


def result_summary(result, platform, origin, destination, depart, back):
    rows = [
        quote for quote in result.prices
        if not back or valid_round_trip(quote, platform, origin, destination, depart, back)
    ]
    data = dict(valid_quotes=len(rows), list_quotes=0, specific_fares=0, calendar_references=0,
                both_legs_verified=0, baggage_unverified=0, baggage_purchase_required=0)
    if back:
        for quote in rows:
            if quote.price_basis == "fliggy_calendar_round_trip_tax":
                data["calendar_references"] += 1
                continue
            if quote.price_basis in ("selected_round_trip_tax", "fliggy_selected_round_trip_tax"):
                data["specific_fares"] += 1
            else:
                data["list_quotes"] += 1
            verified = "待确认" not in checked_baggage_labels(quote).values()
            data["both_legs_verified" if verified else "baggage_unverified"] += 1
            data["baggage_purchase_required"] += requires_baggage_purchase(quote)
    elif any(isinstance(quote, OneWayQuote) for quote in rows):
        data["specific_fares"] = sum(isinstance(quote, OneWayQuote) for quote in rows)

    coverage = result.coverage or {"scope": "unknown", "planned": {}, "actual": {},
                                   "state": "unknown", "termination_reasons": []}
    if result.status in ("unsupported", "skipped"):
        execution = "not_run"
    elif (result.status in ("ok", "empty") and not result.execution_gaps
          and coverage["state"] != "incomplete"):
        execution = "completed"
    else:
        execution = "partial" if rows else "failed"
    return {"execution": execution, "data": data, "coverage": coverage,
            "trace_id": result.diagnostics.get("trace_id")}


def _attach_trace(result, trace, platform, origin, destination, depart, back):
    try:
        reasons = trace.interruptions.copy()
        if (not trace.finished and result.status not in ("ok", "empty", "skipped", "unsupported")
                and result.status not in reasons):
            reasons.append(result.status)
        if (trace.current and trace.current["result"] == "ok" and result.status != "ok"
                and (not trace.finished or result.status == "empty")):
            trace.current["result"] = result.status
        result.coverage = {
            "scope": trace.scope, "planned": trace.limits, "actual": trace.actual,
            "state": ("not_started" if result.status in ("skipped", "unsupported") or
                      (result.status == "login_required" and trace.events
                       and trace.events[-1]["stage"] == "session_load"
                       and trace.events[-1]["result"] == "login_required")
                      else "incomplete" if reasons else
                      "complete" if trace.finished else "unknown"),
            "termination_reasons": reasons,
        }
        result.execution_gaps = trace.gaps
        summary = result_summary(result, platform, origin, destination, depart, back)
        result.diagnostics = trace.finish(summary["execution"], summary["data"]["valid_quotes"])
    except Exception:
        # A trace failure leaves the original outcome and all retained prices usable.
        pass
    return result


def session_failure(platform, origin, destination, depart, back, evidence, run_id=None,
                    session_event=None, *, scope=None):
    result = FetchResult("login_required", evidence=evidence)
    try:
        trace = CollectionTrace(run_id)
        trace.scope = scope or ("round_trip_query" if back else "one_way_query")
        trace.limits = {"searches": 1}
        if session_event:
            trace.events.append(session_event)
        return _attach_trace(result, trace, platform, origin, destination, depart, back)
    except Exception:
        return result


class FetchFailure(Exception):
    def __init__(self, status, evidence, prices=None):
        super().__init__(evidence)
        self.status = status
        self.prices = prices or []


class _Signals(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.statuses = []

    def emit(self, record):
        text = record.getMessage().lower()
        if any(x in text for x in ("timeout", "timed out", "超时")):
            self.statuses.append("timeout")
        elif any(x in text for x in ("验证码", "风控", "1999", "179991", "captcha")):
            self.statuses.append("blocked")
        elif record.exc_info or record.levelno >= logging.ERROR:
            self.statuses.append("error")


def _fetch(crawler, fetch_prices):
    start = time.monotonic()
    signals = _Signals()
    crawler.logger.addHandler(signals)
    try:
        prices = fetch_prices()
        if prices:
            return FetchResult("ok", prices)
        status = next((s for s in ("timeout", "blocked", "error")
                       if s in signals.statuses), "unknown_empty")
        return FetchResult(status, evidence="legacy_log_signal" if signals.statuses
                           else "no_explicit_empty_response")
    except FetchFailure as e:
        return FetchResult(e.status, e.prices, evidence=str(e))
    except Exception as e:
        status = "timeout" if "timeout" in type(e).__name__.lower() else "error"
        return FetchResult(status, evidence=type(e).__name__)
    finally:
        crawler.logger.removeHandler(signals)
        crawler.last_elapsed_ms = int((time.monotonic() - start) * 1000)


def collect(crawler, fc, tc, date, return_date="", *, run_id=None, session_event=None):
    def fetch_prices():
        if not return_date:
            return crawler.fetch(fc, tc, [date])
        method = getattr(crawler, "fetch_round_trip", None)
        if method is None:
            raise FetchFailure("unsupported", "round_trip_not_implemented")
        return method(fc, tc, date, return_date)

    if not return_date and run_id is None:
        return _fetch(crawler, fetch_prices)
    return _collect_traced(crawler, fetch_prices, (fc, tc, date, return_date), run_id, session_event)


def collect_multi_city(crawler, segments, *, checked_baggage=False, hints=(), run_id=None, session_event=None):
    query = segments[0].origin, segments[-1].destination, segments[0].date, ""
    options = {"checked_baggage": True} if checked_baggage else {}
    if hints:
        options["hints"] = hints
    return _collect_traced(crawler, lambda: crawler.fetch_multi_city(segments, **options), query, run_id,
                           session_event)


def _collect_traced(crawler, fetch_prices, query, run_id, session_event):
    try:
        trace = CollectionTrace(run_id)
    except Exception:
        return _fetch(crawler, fetch_prices)
    if session_event:
        trace.events.append(session_event)
    token = ACTIVE.set(trace)
    try:
        result = _fetch(crawler, fetch_prices)
        return _attach_trace(result, trace, getattr(crawler, "name", ""), *query)
    finally:
        ACTIVE.reset(token)
