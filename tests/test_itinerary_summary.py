import json
import logging
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from core.alerter import Alerter
from core.cloud_session import SECRET_NAME, encode_state
from core.collection import FetchFailure
from core.itinerary_summary import ranked_one_way
from core.models import FlightPrice, MultiCityLeg, MultiCityQuote, OneWayQuote
from core.storage import PriceStorage
from crawlers.ctrip import CtripCrawler
from crawlers.ctrip_multi_city import build_url as multi_url
from crawlers.ctrip_one_way import build_url as one_way_url, _matches_search
from main import build_routes, load_config, make_job
from scripts.collection_status import read_status


class ItinerarySummaryTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config("config.monitor.yaml")
        self.multi, self.single = build_routes(self.config)
        self.logger = logging.getLogger("itinerary-summary")
        self.rule = {"confirmed": True, "pieces": 1, "weight_kg": 23,
                     "additional_fee_cny": 0, "rule": "每人1件,每件23公斤"}
        self.state = encode_state({"cookies": [{"name": "cticket", "domain": ".ctrip.com",
                                               "value": "fixture-only-session"}]})

    def multi_quotes(self):
        quote = MultiCityQuote("ctrip", 2666, multi_url(self.multi.segments),
                               (MultiCityLeg("MU515", "东方航空", "10:05", "13:20"),
                                MultiCityLeg("MU518", "东方航空", "13:55", "14:55")),
                               price_basis="selected_multicity_tax", checked_baggage=(self.rule, self.rule))
        return [replace(quote, price=2500, checked_baggage=()), quote,
                replace(quote, price=2700, legs=(replace(quote.legs[0], flight_no="MU225",
                                                         depart_time="08:55"), quote.legs[1])),
                replace(quote, price=2700, legs=(quote.legs[0], replace(quote.legs[1], flight_no="MU5088",
                                                                      depart_time="18:15")))]

    def single_quotes(self):
        depart = self.single.dates[0]
        quote = OneWayQuote("ctrip", "OSA", "OIT", depart, 700, "测试航空", "FW055",
                            "07:15", "08:15", source_url=one_way_url("OSA", "OIT", depart))
        return [quote, replace(quote, flight_no="FW057", depart_time="10:10"),
                replace(quote, flight_no="JL2367", price=810, depart_time="17:55"),
                replace(quote, flight_no="FW057", price=900, depart_time="10:10"),
                replace(quote, price=1, depart_date="2099-01-01"),
                FlightPrice("ctrip", "OSA", "OIT", depart, 500)]

    def run_job(self, *, multi_failure=False, single_failure=False, no_session=False, preview=False):
        notifier = None if preview else Mock()
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "prices.db"
            storage = PriceStorage(str(db))
            env = {SECRET_NAME: "" if no_session else self.state, "FLIGHT_MONITOR_RUN_ID": "12345-1",
                   "FLIGHT_MONITOR_EXPORT_DIR": directory}
            with patch.dict("os.environ", env), patch("core.multi_city.datetime") as clock, \
                    patch("core.itinerary_summary.datetime") as summary_clock, \
                    patch.object(CtripCrawler, "fetch_multi_city") as multi, \
                    patch.object(CtripCrawler, "fetch") as single, \
                    patch.object(CtripCrawler, "fetch_round_trip") as old:
                clock.now.return_value = summary_clock.now.return_value = datetime(2027, 1, 1)
                if multi_failure:
                    multi.side_effect = FetchFailure("blocked", "verification_page")
                else:
                    multi.return_value = self.multi_quotes()
                if single_failure:
                    single.side_effect = FetchFailure("empty", "explicit_no_available_one_way")
                else:
                    single.return_value = self.single_quotes()
                make_job(self.config, self.logger, storage, Alerter(self.logger, notifier, storage),
                         cloud=True, cloud_platform="ctrip" if preview else None)()
            old.assert_not_called()
            if no_session:
                multi.assert_not_called()
                single.assert_not_called()
            else:
                multi.assert_called_once_with(self.multi.segments, checked_baggage=True)
                single.assert_called_once_with("OSA", "OIT", ["2027-02-21"])
            report = json.loads((Path(directory) / "itinerary-summary.json").read_text(encoding="utf-8"))
            status, evidence = read_status(db, run_id="12345-1")
            self.assertEqual(len(status["collection_runs"]), 2)
            self.assertNotIn("fixture-only-session", json.dumps(evidence))
        return report, notifier

    def test_full_round_sends_both_sections_in_one_message(self):
        report, notifier = self.run_job()
        notifier.send.assert_called_once()
        _, text = notifier.send.call_args.args
        for fragment in ("2027-02-16 上海→大阪", "2027-02-23 福冈→上海", "2027-02-21 大阪→大分",
                         "¥2,666.00", "¥700.00", "每件23公斤", "FW057"):
            self.assertIn(fragment, text)
        multi, single = report["routes"]
        self.assertEqual(len(multi["ranked"]), 3)
        self.assertEqual([row["flight_no"] for row in single["ranked"]], ["FW057", "FW055", "JL2367"])

    def test_failures_are_included_in_the_same_message(self):
        report, notifier = self.run_job(multi_failure=True, single_failure=True)
        notifier.send.assert_called_once()
        self.assertIn("查询受阻", notifier.send.call_args.args[1])
        self.assertIn("明确无票", notifier.send.call_args.args[1])
        self.assertTrue(all(not route["ranked"] for route in report["routes"]))

    def test_missing_cloud_state_records_both_routes_without_request(self):
        report, notifier = self.run_job(no_session=True)
        notifier.send.assert_called_once()
        self.assertEqual([route["results"][0]["status"] for route in report["routes"]],
                         ["login_required", "login_required"])

    def test_preview_exports_both_routes_without_a_notifier(self):
        report, notifier = self.run_job(preview=True)
        self.assertIsNone(notifier)
        self.assertEqual(len(report["routes"]), 2)

    def test_one_way_rejects_wrong_dates_and_unqualified_prices(self):
        self.assertEqual([q.flight_no for q in ranked_one_way(
            self.single, self.single.dates[0], self.single_quotes())], ["FW057", "FW055", "JL2367"])
        url = one_way_url("OSA", "OIT", self.single.dates[0])
        self.assertTrue(_matches_search(url, url))
        self.assertFalse(_matches_search(url.replace("2027-02-21", "2027-02-22"), url))
