"""Read-only private status and itinerary quote export."""
import argparse
from contextlib import closing
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.collection_trace import RUN_ID, safe_public_url


MAX_EVIDENCE_FILE_BYTES = 256 * 1024
EXECUTION_LABELS = {
    "completed": "完整", "partial": "部分完成", "failed": "完全失败", "not_run": "未执行",
}


def read_status(db, stale_hours=24, run_id=None):
    uri = Path(db).resolve().as_uri() + "?mode=ro"
    status = {"health": [], "round_trip_quotes": []}
    evidence = {"run_id": run_id, "queries": [], "omitted_queries": 0}
    if run_id is not None:
        status.update(run_id=run_id, collection_runs=[])
    if not Path(db).is_file():
        return status, evidence

    with closing(sqlite3.connect(uri, uri=True)) as c:
        c.row_factory = sqlite3.Row
        tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "collection_health" not in tables:
            return status, evidence
        if run_id is None:
            status["health"] = [dict(row) for row in c.execute(
                "SELECT * FROM collection_health ORDER BY query_key")]
            if "collection_run_details" in tables:
                summaries = dict(c.execute(
                    "SELECT h.query_key, d.summary FROM collection_health h JOIN collection_run_details d "
                    "ON d.collection_id = (SELECT max(r.id) FROM collection_runs r WHERE "
                    "r.query_key=h.query_key AND r.checked_at=h.checked_at)"))
                for row in status["health"]:
                    if summary := summaries.get(row["query_key"]):
                        row.update(json.loads(summary))
            status["round_trip_quotes"] = [dict(row) for row in c.execute(
                "SELECT * FROM round_trip_quotes ORDER BY id DESC LIMIT 100")]
        elif "collection_run_details" in tables:
            status["health"] = [dict(row) for row in c.execute(
                "SELECT h.* FROM collection_health h WHERE EXISTS (SELECT 1 "
                "FROM collection_runs r JOIN collection_run_details d ON d.collection_id=r.id "
                "WHERE r.query_key=h.query_key AND r.checked_at=h.checked_at AND d.run_id=?) "
                "ORDER BY h.query_key", (run_id,))]
            health = {row["query_key"]: row for row in status["health"]}
            for row in c.execute(
                "SELECT r.*,d.summary,d.diagnostics FROM collection_run_details d "
                "JOIN collection_runs r ON r.id=d.collection_id WHERE d.run_id=? ORDER BY r.id", (run_id,),
            ):
                record = dict(row)
                record.update(json.loads(record.pop("summary")))
                diagnostic = json.loads(record.pop("diagnostics"))
                status["collection_runs"].append(record)
                if record["query_key"] in health:
                    health[record["query_key"]].update(
                        (key, record[key]) for key in ("execution", "data", "coverage", "trace_id"))
                if diagnostic.get("run_id") == run_id:
                    trace = {**diagnostic, "query_key": record["query_key"],
                             "platform": json.loads(record["query_key"])[0]}
                    evidence["queries"].append(trace)
                    size = len(json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8"))
                    if size > MAX_EVIDENCE_FILE_BYTES - 64:
                        evidence["queries"].pop()
                        evidence["omitted_queries"] += 1
            for row in c.execute(
                "SELECT q.* FROM collection_run_details d JOIN collection_run_quotes l "
                "ON l.collection_id=d.collection_id JOIN round_trip_quotes q ON q.id=l.quote_id "
                "WHERE d.run_id=? ORDER BY q.id DESC LIMIT 100", (run_id,),
            ):
                status["round_trip_quotes"].append(
                    dict(row, source_url=safe_public_url(row["source_url"]), extra="{}"))
        if "multi_city_quotes" in tables:
            sql = "SELECT q.*, '[]' AS ranked_fares FROM multi_city_quotes q"
            if "multi_city_rankings" in tables:
                sql = ("SELECT q.*, COALESCE(r.ranked_fares, '[]') AS ranked_fares FROM multi_city_quotes q "
                       "LEFT JOIN multi_city_rankings r ON r.run_id=q.run_id AND r.query_key=q.query_key")
            args = ()
            if run_id is not None:
                sql += " WHERE q.run_id=?"
                args = (run_id,)
            quotes = []
            for record in c.execute(sql + " ORDER BY q.id DESC LIMIT 100", args):
                row = dict(record)
                url = safe_public_url(row["source_url"]) if run_id is not None else row["source_url"]
                ranked = json.loads(row.pop("ranked_fares"))
                if run_id is not None:
                    ranked = [dict(fare, source_url=safe_public_url(fare["source_url"])) for fare in ranked]
                quotes.append(dict(row, segments=json.loads(row["segments"]),
                                   legs=json.loads(row["legs"]), ranked_with_checked_baggage=ranked, source_url=url))
            if quotes:
                status["multi_city_quotes"] = quotes
        for row in status["health"]:
            row["stale"] = time.time() - row["checked_at"] > stale_hours * 3600
    return status, evidence


def actions_summary(status, process_outcome):
    records = status.get("collection_runs", [])
    outcome = {"success": "采集步骤正常结束",
               "skipped": "采集步骤未运行（查看前置步骤）"}.get(
                   process_outcome, "采集步骤未正常结束（查看步骤日志）")
    lines = ["## 航班采集结果", "", outcome, ""]
    if not records:
        return "\n".join(lines + ["本次运行没有已写入的采集记录。", ""])
    lines += [
        "| 平台 | 航线与日期 | 执行结果 | 原始状态 | 列表价 / 具体票档 / 日历参考价 | 两程规则已读 / 规则待核实 / 需加购 | 覆盖 |",
        "| --- | --- | --- | --- | ---: | ---: | --- |",
    ]
    for record in records:
        platform, origin, destination, depart, back, *multi_city = json.loads(record["query_key"])
        data, coverage = record["data"], record["coverage"]
        label = EXECUTION_LABELS[record["execution"]]
        coverage_label = {"complete": "有界扫描完成", "incomplete": "未完成",
                          "not_started": "未开始", "unknown": "未知"}[coverage["state"]]
        if multi_city:
            itinerary = " / ".join(f"{fc}–{tc} {day}" for fc, tc, day in multi_city[0])
            lines.append(f"| {platform} | {itinerary} | {label} | `{record['status']}` | "
                         f"整单报价 {data.get('multi_city_quotes', 0)} | "
                         f"各段托运已核实 {data.get('multi_city_baggage_options', 0)} | {coverage_label} |")
            continue
        lines.append(
            f"| {platform} | {origin}–{destination} {depart} {back} | {label} | `{record['status']}` | "
            f"{data['list_quotes']} / {data['specific_fares']} / {data['calendar_references']} | "
            f"{data['both_legs_verified']} / {data['baggage_unverified']} / {data['baggage_purchase_required']} | "
            f"{coverage_label} |")
    latest_by_query = {record["query_key"]: record for record in records}
    for quote in status.get("multi_city_quotes", []):
        segments = quote["segments"]
        itinerary = " / ".join(f"{fc}–{tc} {day}" for fc, tc, day in segments)
        lines += ["", f"### {itinerary} · 各段含免费托运"]
        record = latest_by_query.get(quote["query_key"], {})
        coverage = record.get("coverage") or {}
        actual = coverage.get("actual") or {}
        if "outbounds_discovered" in actual:
            lines += ["", f"发现 {actual['outbounds_discovered']} 个去程候选，"
                      f"展开 {actual.get('pairs_scanned', 0)} 个航班组合。"]
        if "elapsed_ms" in record:
            times = [f"采集 {record['elapsed_ms'] / 1000:.1f} 秒"]
            if "first_verified_offer_ms" in actual:
                times.append(f"首条核实用时 {actual['first_verified_offer_ms'] / 1000:.1f} 秒")
            if "three_verified_offers_ms" in actual:
                times.append(f"前三条首次齐备用时 {actual['three_verified_offers_ms'] / 1000:.1f} 秒")
            lines += ["", "，".join(times) + "。"]
        ranked = quote["ranked_with_checked_baggage"]
        if not ranked:
            lines += ["", "本轮暂无各段托运均已核实的可列方案。"]
            continue
        lines += ["", "| 名次 | 整单含税价 | 航班、当地时刻及托运额 |",
                  "| ---: | ---: | --- |"]
        for index, fare in enumerate(ranked, 1):
            details = " / ".join(f"{leg['flight_no']} {leg['depart_time']}–{leg['arrive_time']} · {rule['rule']}"
                                 for leg, rule in zip(fare["legs"], fare["checked_baggage"]))
            lines.append(f"| {index} | ¥{fare['price']:,.2f} | {details} |")
    lines += ["", "两程规则已读包含明确无免费托运的票档。需加购单独计数，可与前两项重叠。"
              "日历价仅供日期参考。含两程免费托运的已核实票档见 `comparison.json` 的 `ranked_verified`。",
              "", "阶段、原始原因与覆盖明细见 `collection-status.json` 和 `collection-evidence.json`。", ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/prices.db")
    ap.add_argument("--out", default="data/collection-status.json")
    ap.add_argument("--stale-hours", type=float, default=24)
    ap.add_argument("--run-id")
    ap.add_argument("--evidence-out")
    ap.add_argument("--summary")
    ap.add_argument("--process-outcome", default="")
    args = ap.parse_args()
    if args.run_id is not None and not RUN_ID.fullmatch(args.run_id):
        ap.error("Invalid --run-id")
    if (args.summary or args.evidence_out) and args.run_id is None:
        ap.error("--summary and --evidence-out require --run-id")
    status, evidence = read_status(args.db, args.stale_hours, args.run_id)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.evidence_out:
        Path(args.evidence_out).write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.summary:
        with Path(args.summary).open("a", encoding="utf-8") as transcript:
            transcript.write(actions_summary(status, args.process_outcome))
    print(f"Status written to {out}")


if __name__ == "__main__":
    main()
