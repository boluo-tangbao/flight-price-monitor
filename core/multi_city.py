"""Configuration and monitoring for a whole multi-city itinerary."""

import json
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .baggage import multi_city_baggage_verified
from .collection import FetchResult, collect_multi_city, session_failure
from .flight_ranking import TOP_FARES, itinerary_time_key
from .models import MultiCitySegment, Route


def build_multi_city_route(config):
    rows = config.get("segments")
    if not isinstance(rows, list) or not 2 <= len(rows) <= 4:
        raise ValueError("multi_city requires 2–4 segments")
    if "dates" in config or "return_dates" in config:
        raise ValueError("Put multi_city dates in each segment")
    segments = []
    for index, row in enumerate(rows, 1):
        try:
            origin = str(row["from"]).strip().upper()
            destination = str(row["to"]).strip().upper()
            day = str(row["date"])
            if (not re.fullmatch("[A-Z]{3}", origin) or not re.fullmatch("[A-Z]{3}", destination)
                    or origin == destination or date.fromisoformat(day).isoformat() != day):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"multi_city segment {index} requires different city codes and a YYYY-MM-DD date") from None
        if segments and day < segments[-1].date:
            raise ValueError("multi_city segment dates must be in travel order")
        segments.append(MultiCitySegment(origin, destination, day))
    first, last = segments[0], segments[-1]
    return Route(
        first.origin, config.get("from_name", first.origin),
        last.destination, config.get("to_name", last.destination), [first.date],
        alert_threshold=float(config.get("alert_threshold", 0) or 0), trip_type="multi_city",
        checked_baggage_required=bool(config.get("checked_baggage_required", False)),
        segments=tuple(segments),
    )


def segment_rows(segments):
    return [[segment.origin, segment.destination, segment.date] for segment in segments]


def multi_city_query_parts(platform, route):
    return [platform, route.from_code, route.to_code, route.segments[0].date, "",
            segment_rows(route.segments)]


def itinerary_label(segments):
    return " / ".join(f"{s.origin}→{s.destination} {s.date}" for s in segments)


def alert_key(platform, segments):
    return "multi_city:" + json.dumps([platform, *segment_rows(segments)], separators=(",", ":"))


def ranked_multi_city_fares(quotes):
    ranked = sorted((quote for quote in quotes if multi_city_baggage_verified(quote)), key=lambda q: (
        q.price, itinerary_time_key(*(leg.depart_time for leg in q.legs)),
        tuple(leg.flight_no for leg in q.legs),
    ))
    distinct = {}
    for quote in ranked:
        distinct.setdefault(tuple(quote.legs), quote)
    return list(distinct.values())[:TOP_FARES]


def monitor_multi_city(route, crawler, health, alerter, logger, run_id, *, session_error=None,
                       session_event=None, notify=True):
    depart = route.segments[0].date
    elapsed_ms = 0
    if depart < datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat():
        result = FetchResult("skipped", evidence="multi_city_departure_passed")
    elif session_error:
        result = session_failure("ctrip", route.from_code, route.to_code, depart, "",
                                 session_error, run_id, session_event, scope="ctrip_multi_city")
    else:
        result = collect_multi_city(crawler, route.segments,
                                    checked_baggage=route.checked_baggage_required,
                                    hints=health.multi_city_hints(route) if route.checked_baggage_required else (),
                                    run_id=run_id,
                                    session_event=session_event)
        elapsed_ms = crawler.last_elapsed_ms
    health.record("ctrip", route, depart, "", result, elapsed_ms, run_id=run_id)
    logger.info("[多程采集] 携程 %s %s (%dms) %s", itinerary_label(route.segments),
                result.status, elapsed_ms, result.evidence)
    if not notify:
        return result
    if route.checked_baggage_required:
        alerter.report_multi_city_fares(route, ranked_multi_city_fares(result.prices))
    else:
        for quote in result.prices:
            alerter.check_multi_city(route, quote)
    return result
