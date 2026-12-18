"""Collect the configured journeys and send one current-round report."""

from dataclasses import asdict
from datetime import datetime
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from .alerter import COLLECTION_STATUS, PLATFORM_NAMES
from .collection import FetchFailure, FetchResult, collect, session_failure
from .flight_ranking import TOP_FARES, departure_preference
from .models import OneWayQuote
from .multi_city import monitor_multi_city, ranked_multi_city_fares, segment_rows


CITY_NAMES = {"SHA": "上海", "OSA": "大阪", "FUK": "福冈", "OIT": "大分"}


def _valid_one_way(route, depart, quote):
    return (
        isinstance(quote, OneWayQuote)
        and (quote.from_city, quote.to_city, quote.depart_date) == (route.from_code, route.to_code, depart)
        and quote.currency == "CNY" and quote.price_basis == "selected_one_way_tax"
        and math.isfinite(quote.price) and quote.price > 0 and quote.flight_no
        and departure_preference(quote.depart_time) < 3 and departure_preference(quote.arrive_time) < 3
    )


def ranked_one_way(route, depart, quotes):
    rows = [quote for quote in quotes if _valid_one_way(route, depart, quote)]
    rows.sort(key=lambda q: (q.price, departure_preference(q.depart_time), q.flight_no))
    distinct = {}
    for quote in rows:
        distinct.setdefault((quote.flight_no, quote.depart_time, quote.arrive_time), quote)
    return list(distinct.values())[:TOP_FARES]


def _status(platform, result):
    return {"platform": platform, "status": result.status,
            "coverage": result.coverage.get("state", "unknown"),
            "reason": result.evidence}


def _source_url(builder, *args):
    try:
        return builder(*args)
    except (FetchFailure, ValueError):
        return ""


def _section_lines(section):
    multi = section["type"] == "multi_city"
    if multi:
        sections = section["segments"]
        heading = "，".join(f"{date} {CITY_NAMES.get(city_from, city_from)}→{CITY_NAMES.get(city_to, city_to)}"
                           for city_from, city_to, date in sections)
        lines = [f"### {heading}", "", "**整单含税价，所有航段均含免费托运**"]
    else:
        lines = [f"### {section['date']} {section['from_name']}→{section['to_name']}", "",
                 "**单程含税票价（托运未单独核实）**"]
    if not section["ranked"]:
        lines.extend(["", "本轮暂无已核实的合条件报价。"])
    for index, quote in enumerate(section["ranked"], 1):
        if multi:
            flights = " / ".join(
                f"{leg['flight_no']} {leg['depart_time']}–{leg['arrive_time']}，托运{rule['rule']}"
                for leg, rule in zip(quote["legs"], quote["checked_baggage"])
            )
        else:
            connection = "（中转）" if "/" in quote["flight_no"] else ""
            flights = f"{quote['airline']} {quote['flight_no']} {quote['depart_time']}–{quote['arrive_time']}{connection}"
        lines.extend(["", f"{index}. **¥{quote['price']:,.2f}** · {flights}"])
    if section["source_url"]:
        lines.extend(["", f"[查看携程报价]({section['source_url']})"])
    for row in section["results"]:
        name = PLATFORM_NAMES.get(row["platform"], row["platform"])
        status = COLLECTION_STATUS.get(row["status"], "采集异常")
        coverage = {"complete": "有界扫描完成", "incomplete": "部分覆盖",
                    "not_started": "未执行", "unknown": "覆盖待确认"}.get(row["coverage"], "覆盖待确认")
        lines.extend(["", f"{name} · {status} · {coverage}"])
    return lines


def report_text(report):
    lines = [f"查询时间 {report['checked_at']}（北京时间）", "", "1 位成人经济舱，金额均为人民币。",
             "各榜单按本轮已核实价格升序，同价优先较合适的当地起飞时间。"]
    for section in report["routes"]:
        lines.extend(["", *_section_lines(section)])
    return "\n".join(lines)


def run_itinerary_summary(routes, crawlers, cloud_errors, session_events, health, alerter,
                          logger, storage, run_id, *, export_dir=None):
    from crawlers.ctrip_multi_city import build_url as multi_url
    from crawlers.ctrip_one_way import build_url as single_url

    sections = []
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    ctrip = next((crawler for crawler in crawlers if crawler.name == "ctrip"), None)
    for route in routes:
        if route.segments:
            if ctrip is not None:
                result = monitor_multi_city(route, ctrip, health, alerter, logger, run_id,
                                            session_error=cloud_errors.get("ctrip"),
                                            session_event=session_events.get("ctrip"), notify=False)
            else:
                result = FetchResult("unsupported", evidence="ctrip_not_enabled")
                health.record("ctrip", route, route.segments[0].date, "", result, run_id=run_id)
            sections.append({"type": "multi_city", "segments": segment_rows(route.segments),
                             "source_url": _source_url(multi_url, route.segments),
                             "ranked": [asdict(q) for q in ranked_multi_city_fares(result.prices)],
                             "results": [_status("ctrip", result)]})
            continue

        for depart in route.dates:
            if ctrip is None:
                result = FetchResult("unsupported", evidence="ctrip_not_enabled")
            elif depart < today:
                result = FetchResult("skipped", evidence="one_way_departure_passed")
            elif "ctrip" in cloud_errors:
                result = session_failure("ctrip", route.from_code, route.to_code, depart, "",
                                         cloud_errors["ctrip"], run_id, session_events["ctrip"],
                                         scope="ctrip_one_way_details")
            else:
                result = collect(ctrip, route.from_code, route.to_code, depart,
                                 run_id=run_id, session_event=session_events.get("ctrip"))
            elapsed = (ctrip.last_elapsed_ms if ctrip is not None and depart >= today
                       and "ctrip" not in cloud_errors else 0)
            health.record("ctrip", route, depart, "", result, elapsed, run_id=run_id)
            ranked = ranked_one_way(route, depart, result.prices)
            storage.save_many([q for q in result.prices if _valid_one_way(route, depart, q)])
            logger.info("[单程采集] 携程 %s→%s %s %s (%dms)", route.from_code, route.to_code, depart,
                        result.status, elapsed)
            # Export only the fields used in the report; the legacy extra column is private.
            sections.append({"type": "one_way", "date": depart,
                             "from_name": route.from_name, "to_name": route.to_name,
                             "source_url": _source_url(single_url, route.from_code, route.to_code, depart),
                             "ranked": [{key: getattr(q, key) for key in
                                         ("price", "airline", "flight_no", "depart_time", "arrive_time", "price_basis")}
                                        for q in ranked],
                             "results": [_status("ctrip", result)]})

    report = {"run_id": run_id, "checked_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="minutes"),
              "routes": sections}
    title = "日本行程机票 · 多程与单程前三"
    description = report_text(report)
    logger.info("[行程汇总] %s\n%s", title, description)
    if export_dir:
        directory = Path(export_dir)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "itinerary-summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                           encoding="utf-8")
        (directory / "itinerary-summary.md").write_text(f"## {title}\n\n{description}\n", encoding="utf-8")
    if alerter.notifier:
        alerter.notifier.send(title, description)
    return report
