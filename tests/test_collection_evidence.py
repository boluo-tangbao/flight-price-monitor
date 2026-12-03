import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Error as BrowserError

from core import collection_trace as trace
from core.collection import FetchFailure, FetchResult, collect, result_summary
from core.health import HealthMonitor
from core.models import RoundTripQuote, Route
from core.round_trip_comparison import cloud_comparison_report, compare_round_trips
from core.storage import PriceStorage
from crawlers.fliggy_fare_details import _inspect_pair
from scripts.collection_status import MAX_EVIDENCE_FILE_BYTES, actions_summary, read_status


TRIP = ("SHA", "OSA", "2027-02-15", "2027-02-22")
ROUTE = Route("SHA", "上海", "OSA", "大阪", [TRIP[2]], return_dates=[TRIP[3]])
RUN_ID = "100-2"
FREE = {"confirmed": True, "pieces": 1, "weight_kg": 20, "additional_fee_cny": 0}


def fare(platform="fliggy", **legs):
    return RoundTripQuote(platform, *TRIP[:3], 2724, return_date=TRIP[3], flight_no="NH976",
                          return_flight_no="MM079", price_basis="selected_round_trip_tax",
                          baggage_offer={"cabin": "economy", "itinerary_confirmed": True,
                                         "tax_inclusive_ticket_confirmed": True, **legs})


def capture(query, platform="fliggy", run_id=RUN_ID):
    crawler = SimpleNamespace(name=platform, logger=logging.getLogger("offline-collection-evidence"),
                              fetch_round_trip=query)
    return collect(crawler, *TRIP, run_id=run_id)


class EvidenceTests(unittest.TestCase):
    def test_fliggy_fares_survive_interruption_during_rule_read(self):
        itinerary = (*TRIP, "上海", "大阪", "https://sijipiao.fliggy.com/ie/flight_search_result.htm")
        for error, status, evidence in (
                (FetchFailure("blocked", "fliggy_desktop_verification_required"),
                 "blocked", "fliggy_desktop_verification_required"),
                (FetchFailure("timeout", "private browser message"), "timeout", "private browser message"),
                (BrowserError("Execution context was destroyed: private browser message"),
                 "error", "fliggy_desktop_context_changed")):
            with self.subTest(status=status):
                diagnostics = dict(fare_cards_seen=0, fare_cards_price_unverified=0,
                                   baggage_hovers=0, fare_cards=[])
                link = Mock()
                links = Mock()
                links.element_handles.return_value = [link, link]

                def query(*_):
                    trace.plan("fliggy_fare_sample", outbound_limit=4, returns_per_outbound_limit=2)
                    trace.step("expand_fares", flight_no="NH976", return_flight_no="MM079")
                    offers = []
                    try:
                        offers.extend(_inspect_pair(Mock(), itinerary, ("NH976", "MM079"), True,
                                                    links, Mock(), diagnostics))
                    except FetchFailure as failure:
                        failure.prices = offers
                        raise
                    return offers

                with patch("crawlers.fliggy_fare_details._fare_text", return_value="fixture"), \
                        patch("crawlers.fliggy_fare_details._fare_price", side_effect=[2724, 2870]), \
                        patch("crawlers.fliggy_fare_details._read_fare_rules",
                              side_effect=["rule_direction_missing", error]):
                    result = capture(query)
                summary = result_summary(result, "fliggy", *TRIP)
                self.assertEqual(result.status, status)
                self.assertEqual(result.evidence, evidence)
                self.assertEqual([q.price for q in result.prices], [2724, 2870])
                self.assertEqual(summary["execution"], "partial")
                self.assertEqual(summary["coverage"]["state"], "incomplete")
                self.assertEqual(summary["data"]["baggage_unverified"], 2)
                self.assertNotIn("private browser message", json.dumps(result.diagnostics))
                rule_events = [e for e in result.diagnostics["events"] if e["stage"] == "read_checked_baggage"]
                self.assertEqual([e["price_cny"] for e in rule_events], [2724, 2870])

    def test_bounded_scan_and_baggage_quality_are_independent(self):
        for legs, execution in (({"outbound": FREE, "inbound": {"rule": "无免费托运"}}, "completed"),
                                ({"outbound": FREE}, "partial")):
            with self.subTest(execution=execution):
                def query(*_):
                    trace.plan("ctrip_fare_sample", return_limit=3)
                    trace.count("pairs_scanned", 3)
                    trace.step("read_checked_baggage", price_cny=2724)
                    trace.baggage_observation(legs)
                    trace.complete()
                    return [fare("ctrip", **legs)]

                result = capture(query, "ctrip")
                summary = result_summary(result, "ctrip", *TRIP)
                self.assertEqual(result.status, "ok")
                self.assertEqual(summary["execution"], execution)
                self.assertEqual(summary["coverage"], {
                    "scope": "ctrip_fare_sample", "planned": {"return_limit": 3},
                    "actual": {"pairs_scanned": 3}, "state": "complete", "termination_reasons": [],
                })
                known = execution == "completed"
                self.assertEqual(summary["data"]["both_legs_verified"], int(known))
                self.assertEqual(summary["data"]["baggage_unverified"], int(not known))
                self.assertEqual(summary["data"]["baggage_purchase_required"], int(known))
                report = compare_round_trips(ROUTE, *TRIP[2:], {"ctrip": result})
                self.assertEqual(report["ranked_verified"], [])

    def test_legacy_ok_has_unknown_scan_coverage(self):
        summary = result_summary(FetchResult("ok", [fare()]), "fliggy", *TRIP)
        self.assertEqual(summary["coverage"]["state"], "unknown")
        self.assertEqual(summary["data"]["baggage_unverified"], 1)

    def test_diagnostic_error_does_not_override_provider_status_or_quotes(self):
        quote = fare()

        def query(*_):
            trace.step("expand_fares")
            trace.note(candidates=2)
            raise FetchFailure("blocked", "fliggy_desktop_verification_required", [quote])

        with patch.object(trace, "_fields", side_effect=ValueError), \
                patch.object(trace.CollectionTrace, "finish", side_effect=ValueError):
            result = capture(query)
        self.assertEqual((result.status, result.evidence, result.prices),
                         ("blocked", "fliggy_desktop_verification_required", [quote]))

    def test_event_whitelist_and_trace_size(self):
        def query(*_):
            for _ in range(500):
                trace.event("read_checked_baggage", url="https://user:pwd@www.ly.com/iflight/book1.html"
                            "?token=secretval&phone=13800138000#private", cookie="session-val",
                            authorization="private", business_code="SECRET1234",
                            flight_no="13800138000",
                            outbound_rule={**FREE, "rule": "secretval 13800138000"}, inbound_rule=FREE,
                            response_type="text/html; account=private")
            trace.complete()
            return [fare(outbound=FREE, inbound=FREE)]

        result = capture(query)
        raw = json.dumps(result.diagnostics, ensure_ascii=False)
        for secret in ("secretval", "13800138000", "session-val", "private", "pwd", "SECRET1234"):
            self.assertNotIn(secret, raw)
        self.assertLessEqual(len(raw.encode("utf-8")), trace.MAX_TRACE_BYTES)
        self.assertLessEqual(len(result.diagnostics["events"]), trace.MAX_EVENTS)
        self.assertGreater(result.diagnostics["dropped_events"], 0)
        self.assertEqual(result.diagnostics["events"][-1]["stage"], "termination")
        self.assertTrue(all(e["elapsed_ms"] >= 0 for e in result.diagnostics["events"]))

    def test_scoped_export_isolated_from_legacy_and_previous_attempt(self):
        with TemporaryDirectory() as temp:
            db = Path(temp) / "prices.db"
            storage = PriceStorage(str(db))
            with storage._conn() as connection:
                connection.executescript("""
                    CREATE TABLE collection_health (
                        query_key TEXT PRIMARY KEY, status TEXT NOT NULL, checked_at REAL NOT NULL,
                        last_success REAL, consecutive_failures INTEGER NOT NULL DEFAULT 0,
                        last_alert REAL, incident_open INTEGER NOT NULL DEFAULT 0);
                    CREATE TABLE collection_runs (
                        id INTEGER PRIMARY KEY, query_key TEXT NOT NULL, status TEXT NOT NULL,
                        checked_at REAL NOT NULL, elapsed_ms INTEGER NOT NULL, row_count INTEGER NOT NULL,
                        evidence TEXT NOT NULL);
                    CREATE TABLE round_trip_quotes (
                        id INTEGER PRIMARY KEY, platform TEXT NOT NULL, from_city TEXT NOT NULL,
                        to_city TEXT NOT NULL, depart_date TEXT NOT NULL, return_date TEXT NOT NULL,
                        price REAL NOT NULL, currency TEXT NOT NULL, price_basis TEXT NOT NULL,
                        source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, extra TEXT NOT NULL);
                    INSERT INTO collection_runs VALUES (1,'legacy-key','ok',1,12,1,'legacy-evidence');
                    INSERT INTO collection_health VALUES ('legacy-key','ok',1,1,0,NULL,0);
                """)
                connection.execute("UPDATE collection_runs SET checked_at=strftime('%s','now')")
            self.assertEqual(read_status(db)[0]["health"][0]["status"], "ok")
            self.assertEqual(read_status(db, run_id=RUN_ID)[0]["collection_runs"], [])
            health = HealthMonitor(storage)
            for run_id in ("100-1", RUN_ID):
                def query(*_):
                    trace.step("select_outbound", candidates=3)
                    for index in range(10):
                        trace.event("select_return", candidates=index)
                    trace.complete()
                    return [fare(outbound=FREE, inbound=FREE)]

                result = capture(query, run_id=run_id)
                quote = result.prices[0]
                quote.source_url = "https://sijipiao.fliggy.com/ie/flight_search_result.htm?token=private-key"
                quote.extra = '{"cookie":"private-key"}'
                collection_id = health.record("fliggy", ROUTE, *TRIP[2:], result, run_id=run_id)
                health.save_round_trip(quote, collection_id)
            status, evidence = read_status(db, run_id=RUN_ID)
            self.assertEqual(len(status["collection_runs"]), 1)
            self.assertEqual(len(status["health"]), 1)
            self.assertEqual(len(status["round_trip_quotes"]), 1)
            self.assertEqual(evidence["queries"][0]["platform"], "fliggy")
            self.assertEqual(evidence["queries"][0]["trace_id"], status["collection_runs"][0]["trace_id"])
            self.assertNotIn("100-1", json.dumps(evidence))
            self.assertNotIn("private-key", json.dumps(status))
            self.assertLess(len(json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8")),
                            MAX_EVIDENCE_FILE_BYTES)
            report = compare_round_trips(ROUTE, *TRIP[2:], {"fliggy": result})
            for field in ("execution", "coverage", "data", "trace_id"):
                self.assertEqual(report["platforms"]["fliggy"][field], status["health"][0][field])
            self.assertNotIn("private-key", json.dumps(cloud_comparison_report(report, RUN_ID)))
            self.assertIn("private-key", report["ranked_ticket"][0]["source_url"])
            self.assertIn("有界扫描完成", actions_summary(status, "success"))
            self.assertIn("未正常结束", actions_summary(status, "failure"))
            with patch("scripts.collection_status.MAX_EVIDENCE_FILE_BYTES", 1024):
                _, limited = read_status(db, run_id=RUN_ID)
            self.assertEqual(limited["queries"], [])
            self.assertEqual(limited["omitted_queries"], 1)
            with storage._conn() as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM collection_runs").fetchone()[0], 3)
                self.assertEqual(connection.execute("SELECT count(*) FROM round_trip_quotes").fetchone()[0], 2)
