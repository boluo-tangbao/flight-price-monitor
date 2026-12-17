"""Durable per-query health and batched, quiet-hours-aware ServerChan alerts."""
import json
import time
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from .collection import result_summary
from .models import MultiCityLeg
from .multi_city import multi_city_query_parts, ranked_multi_city_fares

SCHEMA = """
CREATE TABLE IF NOT EXISTS collection_runs (
 id INTEGER PRIMARY KEY, query_key TEXT NOT NULL, status TEXT NOT NULL,
 checked_at REAL NOT NULL, elapsed_ms INTEGER NOT NULL, row_count INTEGER NOT NULL,
 evidence TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection_health (
 query_key TEXT PRIMARY KEY, status TEXT NOT NULL, checked_at REAL NOT NULL,
 last_success REAL, consecutive_failures INTEGER NOT NULL DEFAULT 0,
 last_alert REAL, incident_open INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS round_trip_quotes (
 id INTEGER PRIMARY KEY, platform TEXT NOT NULL, from_city TEXT NOT NULL,
 to_city TEXT NOT NULL, depart_date TEXT NOT NULL, return_date TEXT NOT NULL,
 price REAL NOT NULL, currency TEXT NOT NULL, price_basis TEXT NOT NULL,
 source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, extra TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS multi_city_quotes (
 id INTEGER PRIMARY KEY, run_id TEXT, query_key TEXT NOT NULL, platform TEXT NOT NULL,
 segments TEXT NOT NULL, legs TEXT NOT NULL, price REAL NOT NULL, currency TEXT NOT NULL,
 price_basis TEXT NOT NULL, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL,
 UNIQUE(run_id, query_key));
CREATE TABLE IF NOT EXISTS multi_city_rankings (
 run_id TEXT, query_key TEXT NOT NULL, ranked_fares TEXT NOT NULL,
 UNIQUE(run_id, query_key));
CREATE INDEX IF NOT EXISTS idx_multi_city_ranking_query ON multi_city_rankings(query_key);
CREATE TABLE IF NOT EXISTS collection_run_details (
 collection_id INTEGER PRIMARY KEY, run_id TEXT, summary TEXT NOT NULL, diagnostics TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS collection_run_details_run ON collection_run_details(run_id);
CREATE TABLE IF NOT EXISTS collection_run_quotes (
 collection_id INTEGER NOT NULL, quote_id INTEGER NOT NULL,
 PRIMARY KEY(collection_id, quote_id));
CREATE TRIGGER IF NOT EXISTS collection_runs_delete_details AFTER DELETE ON collection_runs
BEGIN
 DELETE FROM collection_run_details WHERE collection_id = OLD.id;
 DELETE FROM collection_run_quotes WHERE collection_id = OLD.id;
END;
"""
HEALTHY = {"ok", "empty"}
EXCLUDED = {"unsupported", "skipped"}


class HealthMonitor:
    def __init__(self, storage, notifier=None, config=None):
        self.storage, self.notifier = storage, notifier
        self.config = config or {}
        self.active_queries = set()
        with storage._conn() as c:
            c.executescript(SCHEMA)

    def multi_city_hints(self, route):
        if len(route.segments) != 2:
            return ()
        key = json.dumps(multi_city_query_parts("ctrip", route), ensure_ascii=False, separators=(",", ":"))
        with self.storage._conn() as c:
            row = c.execute("SELECT ranked_fares FROM multi_city_rankings WHERE query_key=? "
                            "ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
        if row is None:
            return ()
        try:
            return tuple(tuple(MultiCityLeg(**leg) for leg in fare["legs"])
                         for fare in json.loads(row[0]) if len(fare["legs"]) == 2)
        except (TypeError, ValueError, KeyError):
            return ()

    def record(self, platform, route, date, ret, result, elapsed_ms=0, now=None, *, run_id=None):
        now = time.time() if now is None else now
        parts = (multi_city_query_parts(platform, route) if route.segments
                 else [platform, route.from_code, route.to_code, date, ret])
        key = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
        run_id = run_id or result.diagnostics.get("run_id")
        self.active_queries.add(key)
        with self.storage._conn() as c:
            old = c.execute("SELECT * FROM collection_health WHERE query_key=?", (key,)).fetchone()
            streak = old["consecutive_failures"] if old else 0
            last = old["last_success"] if old else None
            if result.status in HEALTHY:
                streak = 0
                last = now
            elif result.status not in EXCLUDED:
                streak += 1
            collection_id = c.execute(
                "INSERT INTO collection_runs VALUES(NULL,?,?,?,?,?,?)",
                (key, result.status, now, elapsed_ms, len(result.prices), result.evidence)).lastrowid
            summary = result_summary(result, platform, route.from_code, route.to_code, date, ret)
            if route.segments:
                summary["data"]["multi_city_quotes"] = len(result.prices)
                ranked = ranked_multi_city_fares(result.prices)
                summary["data"]["multi_city_baggage_options"] = len(ranked)
                if ranked:
                    c.execute(
                        "INSERT INTO multi_city_rankings (run_id,query_key,ranked_fares) VALUES(?,?,?) "
                        "ON CONFLICT(run_id,query_key) DO UPDATE SET ranked_fares=excluded.ranked_fares",
                        (run_id, key, json.dumps([asdict(quote) for quote in ranked], ensure_ascii=False)),
                    )
                for quote in result.prices[:1]:
                    c.execute(
                        "INSERT INTO multi_city_quotes "
                        "(run_id,query_key,platform,segments,legs,price,currency,price_basis,source_url,fetched_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,query_key) DO UPDATE SET "
                        "legs=excluded.legs,price=excluded.price,price_basis=excluded.price_basis,"
                        "source_url=excluded.source_url,fetched_at=excluded.fetched_at",
                        (run_id, key, quote.platform, json.dumps(parts[-1]),
                         json.dumps([asdict(leg) for leg in quote.legs], ensure_ascii=False),
                         quote.price, quote.currency, quote.price_basis, quote.source_url, quote.fetched_at),
                    )
            c.execute("INSERT INTO collection_run_details VALUES(?,?,?,?)",
                      (collection_id, run_id,
                       json.dumps(summary, ensure_ascii=False),
                       json.dumps(result.diagnostics, ensure_ascii=False)))
            c.execute("INSERT INTO collection_health(query_key,status,checked_at,last_success,consecutive_failures) "
                      "VALUES(?,?,?,?,?) ON CONFLICT(query_key) DO UPDATE SET status=excluded.status, "
                      "checked_at=excluded.checked_at,last_success=excluded.last_success, "
                      "consecutive_failures=excluded.consecutive_failures",
                      (key, result.status, now, last, streak))
            # Bounded detailed history; keep current health across process restarts.
            c.execute("DELETE FROM collection_runs WHERE checked_at < ?", (now - 90 * 86400,))
        return collection_id

    def notify(self, now=None):
        if not self.notifier or not self.config.get("enabled", False):
            return
        now = time.time() if now is None else now
        clock = datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai")).strftime("%H:%M")
        start, end = self.config.get("quiet_start", "23:00"), self.config.get("quiet_end", "07:00")
        if start and end and ((start <= clock < end) if start < end else
                             (clock >= start or clock < end) if start > end else False):
            return
        due = []
        with self.storage._conn() as c:
            for row in c.execute("SELECT * FROM collection_health"):
                if row["query_key"] not in self.active_queries:
                    continue
                if row["status"] in EXCLUDED:
                    continue
                recovery = row["status"] in HEALTHY and row["incident_open"]
                failure = (row["consecutive_failures"] >= int(self.config.get("failure_threshold", 3))
                           and now - (row["last_alert"] or 0) >=
                           float(self.config.get("cooldown_hours", 6)) * 3600)
                if recovery or failure:
                    due.append((dict(row), bool(recovery)))
        if not due:
            return
        due = due[:30]
        lines = [f'- {r["query_key"]}: {"恢复" if recovered else r["status"]}；'
                 f'连续失败 {r["consecutive_failures"]}；最近成功 {r["last_success"] or "从未"}'
                 for r, recovered in due]
        if self.notifier.send("机票采集状态提醒", "\n".join(lines)):
            with self.storage._conn() as c:
                for row, recovered in due:
                    c.execute("UPDATE collection_health SET last_alert=?,incident_open=? WHERE query_key=?",
                              (now, 0 if recovered else 1, row["query_key"]))

    def save_round_trip(self, quote, collection_id=None):
        with self.storage._conn() as c:
            quote_id = c.execute("INSERT INTO round_trip_quotes VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
                      (quote.platform, quote.from_city, quote.to_city, quote.depart_date,
                       quote.return_date, quote.price, quote.currency, quote.price_basis,
                       quote.source_url, quote.fetched_at, quote.extra)).lastrowid
            if collection_id is not None:
                c.execute("INSERT INTO collection_run_quotes VALUES(?,?)", (collection_id, quote_id))

    def view(self):
        with self.storage._conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT h.*, d.summary FROM collection_health h LEFT JOIN collection_run_details d ON "
                "d.collection_id = (SELECT max(r.id) FROM collection_runs r WHERE r.query_key=h.query_key "
                "AND r.checked_at=h.checked_at) ORDER BY h.query_key")]
        for row in rows:
            if summary := row.pop("summary"):
                row.update(json.loads(summary))
        return rows
