import json
import logging
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from core.alerter import Alerter
from core.cloud_session import SECRET_NAME, encode_state
from core.collection import FetchFailure, FetchResult, collect_multi_city
from core.flight_ranking import itinerary_time_key
from core.health import HealthMonitor
from core.multi_city import alert_key, ranked_multi_city_fares
from core.storage import PriceStorage
from crawlers.ctrip import CtripCrawler
from crawlers.ctrip_multi_city import build_url, parse_quote
from crawlers.ctrip_multi_city_fares import (PICK_FIRST, PICK_RETURN, _chosen_first, _list_offer,
                                           _ordered, _pair_fares, _prioritize, _restore_outbound_list,
                                           _reveal_cards, read_fares)
from main import build_routes, load_config, make_job
from scripts.collection_status import actions_summary, read_status


HOME = "https://flights.ctrip.com/"
SEGMENTS = [
    {"from": "SHA", "to": "OSA", "date": "2099-02-15"},
    {"from": "TYO", "to": "SHA", "date": "2099-02-22"},
]
CONFIG = {"trip_type": "multi_city", "segments": SEGMENTS, "alert_threshold": 2800}
CARD = """多程超低价
1
测试航空
IJ004 A320
2月15日 10:00
浦东机场
2月15日 13:00
关西机场
2
测试航空
MM304 A320
2月22日 17:00
成田机场
2月22日 20:00
浦东机场
¥2,184.50
多程含税价
"""


class MultiCityTests(unittest.TestCase):
    def setUp(self):
        self.route, = build_routes({"routes": [CONFIG]})
        self.url = build_url(self.route.segments)
        self.logger = logging.getLogger("multi-city-test")

    def test_example_and_config_validation(self):
        root = Path(__file__).resolve().parents[1]
        route, = build_routes(load_config(root / "config.multicity.example.yaml"))
        self.assertEqual(len(route.segments), 2)
        self.assertTrue(build_url(route.segments).endswith("adult=1&child=0&infant=0"))
        self.assertIn("/multi-sha-osa-tyo-sha?depdate=2099-02-15_2099-02-22", self.url)
        for changes in (
            {"segments": SEGMENTS[:1]}, {"segments": SEGMENTS[::-1]},
            {"segments": [*SEGMENTS[:1], {"from": "TYO", "to": "TYO", "date": "2099-02-22"}]},
            {"segments": [*SEGMENTS[:1], {"from": "TYO", "to": "SHA", "date": "2099-02-30"}]},
            {"return_dates": ["2099-02-22"]}, {"trip_type": "round_trip"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                build_routes({"routes": [{**CONFIG, **changes}]})

    def test_parser_requires_the_total_label_and_same_dates_in_the_same_card(self):
        quote = parse_quote(CARD, self.route.segments, self.url)
        self.assertEqual(quote.price, 2184.5)
        self.assertEqual([leg.flight_no for leg in quote.legs], ["IJ004", "MM304"])
        for text in (
            CARD.replace("多程含税价", "单程含税价"),
            CARD.replace("2月22日 17:00", "2月23日 17:00"),
            CARD.replace("2\n测试航空", "多程超低价\n2\n测试航空"),
            CARD.replace("2\n测试航空", "3\n测试航空"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_quote(text, self.route.segments, self.url))

    def collect(self, *, home_status=200, home_body="携程首页", cookies=None,
                result_body=CARD, actual_url=None, timeout=0, checked_baggage=False):
        crawler = CtripCrawler({"timeout_seconds": timeout}, self.logger)
        home, result = Mock(url=HOME), Mock(url=actual_url or self.url)
        home.goto.return_value = SimpleNamespace(status=home_status, url=HOME)
        result.goto.return_value = SimpleNamespace(status=200, url=result.url)
        home.inner_text.return_value = home_body
        if isinstance(result_body, list):
            result.inner_text.side_effect = result_body
        else:
            result.inner_text.return_value = result_body
        context = Mock()
        context.cookies.return_value = [{"name": "cticket"}] if cookies is None else cookies

        @contextmanager
        def browser():
            self.assertFalse(crawler.use_mobile)
            yield context

        def new_page(ctx):
            self.assertIs(ctx, context)
            if home.goto.called:
                home.close.assert_called_once()
                context.cookies.assert_called_once_with([HOME])
                return result
            return home

        with patch.object(crawler, "browser", browser), patch.object(crawler, "new_page", new_page):
            outcome = collect_multi_city(crawler, self.route.segments, checked_baggage=checked_baggage)
        self.assertTrue(crawler.use_mobile)
        return outcome, home, result

    def test_multi_city_request_only_after_homepage_is_ready(self):
        outcome, home, result = self.collect()
        self.assertEqual(outcome.status, "ok")
        home.goto.assert_called_once()
        result.goto.assert_called_once_with(self.url, wait_until="domcontentloaded", timeout=0)
        self.assertEqual(outcome.coverage["actual"]["searches"], 1)
        self.assertEqual(outcome.coverage["state"], "complete")

    def test_delayed_multi_city_card_does_not_trigger_another_search(self):
        outcome, _, result = self.collect(result_body=["正在加载", CARD], timeout=2)
        self.assertEqual(outcome.status, "ok")
        result.goto.assert_called_once()
        result.wait_for_timeout.assert_called_once()

    def test_baggage_scan_can_start_from_flight_list_without_a_promotional_card(self):
        text = "东方航空\nMU515 空客330(大)\n¥2686起\n多程含税价\n选为第1程"
        with patch("crawlers.ctrip_multi_city_fares.read_fares", side_effect=FetchFailure(
                "unverified", "multi_city_no_verified_fare")) as detail:
            outcome, _, search = self.collect(result_body=text, checked_baggage=True)
        self.assertEqual(outcome.status, "unverified")
        self.assertEqual(outcome.prices, [])
        self.assertEqual(detail.call_args.args[2], self.url)
        self.assertIsNone(detail.call_args.kwargs["base"])
        self.assertEqual(outcome.coverage["actual"]["fare_scan_started_without_headline"], 1)
        search.goto.assert_called_once()

    def test_preflight_failure_never_opens_the_result_page(self):
        for options, status in (({"home_status": 403}, "blocked"),
                                ({"home_body": "请先登录"}, "login_required"),
                                ({"home_body": "请完成安全验证"}, "blocked"),
                                ({"cookies": []}, "error")):
            with self.subTest(options=options):
                outcome, home, result = self.collect(**options)
                home.goto.assert_called_once()
                result.goto.assert_not_called()
                self.assertEqual(outcome.status, status)
                self.assertNotIn("searches", outcome.coverage["actual"])

    def test_wrong_context_and_unproven_price_do_not_pass(self):
        for options, status in (
            ({"actual_url": self.url.replace("2099-02-22", "2099-02-23")}, "unverified"),
            ({"result_body": "¥500起\n¥900起"}, "unverified"),
            ({"result_body": "暂无可售多程"}, "empty"),
            ({"result_body": "请完成安全验证"}, "blocked"),
        ):
            with self.subTest(options=options):
                outcome, _, _ = self.collect(**options)
                self.assertEqual(outcome.status, status)
                self.assertEqual(outcome.prices, [])

    def test_scheduled_entry_stores_total_and_dedupes_price_alert(self):
        quote = parse_quote(CARD, self.route.segments, self.url)
        config = {"routes": [CONFIG], "platforms": ["ctrip"]}
        notifier = Mock()
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "prices.db"
            storage = PriceStorage(str(db))
            with patch.object(CtripCrawler, "fetch_multi_city", return_value=[quote]) as fetch:
                job = make_job(config, self.logger, storage, Alerter(self.logger, notifier, storage))
                first_run = "123-1"
                with patch.dict("os.environ", {"FLIGHT_MONITOR_RUN_ID": first_run}):
                    job()
                with patch.dict("os.environ", {"FLIGHT_MONITOR_RUN_ID": "124-1"}):
                    job()
            self.assertEqual(fetch.call_count, 2)
            fetch.assert_called_with(self.route.segments)
            notifier.send.assert_called_once()
            self.assertIn("MM304", notifier.send.call_args.args[1])
            self.assertIn("托运待核实", notifier.send.call_args.args[1])
            self.assertEqual(storage.get_alert_state(alert_key("ctrip", self.route.segments)), 2184.5)
            with storage._conn() as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM flight_prices").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT count(*) FROM round_trip_quotes").fetchone()[0], 0)
            status, _ = read_status(db, run_id=first_run)
            row, = status["multi_city_quotes"]
            self.assertEqual((row["price"], row["price_basis"]), (2184.5, "page_multicity_total"))
            self.assertNotIn("?", row["source_url"])
            self.assertEqual(row["legs"][1]["flight_no"], "MM304")
            self.assertEqual(json.loads(status["collection_runs"][0]["query_key"])[-1], row["segments"])
            self.assertIn("整单报价 1", actions_summary(status, "success"))

            baggage_notifier = Mock()
            with patch.object(CtripCrawler, "fetch_multi_city", return_value=[quote]):
                make_job({"platforms": ["ctrip"], "routes": [{**CONFIG, "checked_baggage_required": True}]},
                         self.logger, storage, Alerter(self.logger, baggage_notifier, storage))()
            baggage_notifier.send.assert_not_called()
            self.assertEqual(len(read_status(db)[0]["multi_city_quotes"]), 3)

    def test_cloud_session_precheck_short_circuits_mixed_monitoring(self):
        rt = {"trip_type": "round_trip", "from": "SHA", "to": "OSA",
              "dates": ["2099-02-15"], "return_dates": ["2099-02-22"]}
        config = {"routes": [rt, CONFIG], "comparison": {"platforms": ["ctrip"]}}
        with tempfile.TemporaryDirectory() as directory:
            storage = PriceStorage(str(Path(directory) / "prices.db"))
            with patch("main.detach_cloud_states", return_value={}), \
                    patch.object(CtripCrawler, "browser") as browser:
                make_job(config, self.logger, storage, Alerter(self.logger, storage=storage),
                         comparison=True, cloud=True)()
            browser.assert_not_called()
            health = read_status(storage.db_path)[0]["health"]
            self.assertEqual([row["status"] for row in health], ["login_required", "login_required"])
            self.assertTrue(any(row["coverage"]["scope"] == "ctrip_multi_city" for row in health))

    def test_price_then_departure_decides_top_three_with_verified_baggage(self):
        base = parse_quote(CARD, self.route.segments, self.url)
        allowance = {"confirmed": True, "weight_kg": 20, "additional_fee_cny": 0, "rule": "20 kg"}
        pref, early, late, unknown = (
            replace(base.legs[0], depart_time=start, flight_no=f"IJ00{index}")
            for index, start in enumerate(("10:00", "09:59", "18:00", ""), 1)
        )
        self.assertLess(itinerary_time_key("17:59", "10:00"), itinerary_time_key("10:00", "09:59"))
        self.assertLess(itinerary_time_key("09:59", "09:59"), itinerary_time_key("10:00", "18:00"))
        quoted = [replace(base, price=price, legs=(leg, base.legs[1]),
                          price_basis="selected_multicity_tax", checked_baggage=(allowance, allowance))
                  for leg, price in ((unknown, 3000), (late, 3100), (early, 3100), (pref, 3100))]
        unverified = replace(quoted[0], price=2000, checked_baggage=(allowance, {"no_free": True}))
        self.assertEqual([quote.legs[0] for quote in ranked_multi_city_fares([base, unverified, *quoted])],
                         [unknown, pref, early])

    def test_included_fare_beats_a_cheaper_base_fare_and_its_baggage_bundle(self):
        base = parse_quote(CARD, self.route.segments, self.url)
        allowance = {"confirmed": True, "weight_kg": 23, "additional_fee_cny": 0, "rule": "23 kg"}
        bundle = replace(base, price=3005, price_basis="selected_multicity_tax",
                         checked_baggage=(allowance, allowance))
        included = replace(bundle, price=2686, legs=(replace(base.legs[0], flight_no="MU515"),
                                                    replace(base.legs[1], flight_no="MU518")))
        self.assertEqual(ranked_multi_city_fares([replace(base, price=2500), bundle, included]),
                         [included, bundle])

    def test_return_card_keeps_total_context_and_flight_times(self):
        text = ("东方航空\nMU518 空客321(中)\n13:55\n福冈国际机场\n14:55\n浦东国际机场\n"
                "2小时航班详情\n¥3059起\n多程含税价\n订票\n剩4张")
        price, leg = _list_offer(text, PICK_RETURN)
        self.assertEqual((price, leg.flight_no, leg.depart_time), (3059, "MU518", "13:55"))
        self.assertIsNone(_list_offer(text.replace("多程含税价", "单程价"), PICK_RETURN))
        first = parse_quote(CARD, self.route.segments, self.url).legs[0]
        banner = "已选航程\n测试航空\n02月15日 10:00\n02月15日 13:00\n第二程：福冈上海02月22日周二"
        self.assertTrue(_chosen_first(banner, self.route.segments, first, True))
        self.assertFalse(_chosen_first(banner.replace("02月22日", "02月23日"), self.route.segments, first, True))

    def test_lazy_loaded_carriers_enter_the_fare_scan_before_repeat_carriers(self):
        template = parse_quote(CARD, self.route.segments, self.url).legs[0]
        spring = replace(template, flight_no="9C6565", depart_time="10:45")
        spring_second = replace(template, flight_no="9C6581", depart_time="15:15")
        eastern = replace(template, flight_no="MU515", depart_time="10:05")
        first_batch = [(2586, spring, Mock(), Mock()), (2586, spring_second, Mock(), Mock())]
        later_offer = (2686, eastern, Mock(**{"count.return_value": 1}), Mock(**{"count.return_value": 1}))
        cards, wait, page = Mock(), Mock(), Mock()
        cards.count.return_value = len(first_batch)

        def reveal_later():
            cards.count.return_value = len(first_batch) + 1

        cards.last.scroll_into_view_if_needed.side_effect = lambda **options: reveal_later()
        wait.until.side_effect = lambda check, seconds: check()

        def card_snapshot(*args):
            return [*first_batch, later_offer] if cards.count() > 2 else first_batch

        with patch("crawlers.ctrip_multi_city_fares._flight_cards", return_value=cards), \
                patch("crawlers.ctrip_multi_city_fares._cards", side_effect=card_snapshot), \
                patch("crawlers.ctrip_multi_city_fares._active_card",
                      side_effect=lambda *args: later_offer[2:] if cards.count() > 2 else None):
            offers = _reveal_cards(page, wait, PICK_FIRST, 2)
            self.assertEqual([leg.flight_no for _, leg in _ordered(offers)],
                             ["9C6565", "MU515", "9C6581"])
            self.assertEqual(_ordered(offers, preferred_carrier="MU")[0][1], eastern)
            shared = replace(eastern, flight_no="MU8649", depart_time="10:00", codeshare=True)
            self.assertEqual(_ordered([*offers, (2686, shared, Mock(), Mock())], preferred_carrier="MU")[0][1],
                             eastern)
            self.assertEqual(_reveal_cards(page, wait, PICK_FIRST, 2, target=eastern),
                             later_offer[2:])

    def test_reselecting_hydrates_the_known_offscreen_flight_before_clicking(self):
        template = parse_quote(CARD, self.route.segments, self.url).legs[0]
        eastern = replace(template, flight_no="MU515", depart_time="10:05")
        cards, page, wait = Mock(), Mock(), Mock()
        shell = cards.filter.return_value.filter.return_value.filter.return_value
        shell.count.return_value = 1
        wait.until.side_effect = lambda check, seconds: check()
        exact = Mock(), Mock()
        with patch("crawlers.ctrip_multi_city_fares._flight_cards", return_value=cards), \
                patch("crawlers.ctrip_multi_city_fares._cards", return_value=[]), \
                patch("crawlers.ctrip_multi_city_fares._active_card", side_effect=[None, exact]) as find:
            self.assertEqual(_reveal_cards(page, wait, PICK_FIRST, 2, target=eastern), exact)
        shell.evaluate.assert_called_once()
        self.assertEqual(find.call_count, 2)

    def test_exact_fare_cutoff_keeps_ties_and_ends_after_the_lowest_verified_fare(self):
        base = parse_quote(CARD, self.route.segments, self.url)
        allowance = {"confirmed": True, "weight_kg": 23, "additional_fee_cny": 0, "rule": "23 kg"}
        popup, wait, card, control, rows = Mock(), MagicMock(), Mock(), Mock(), Mock()
        wait.until.side_effect = lambda read, seconds: read()
        popup.open.return_value = None
        seats = [(2500, "经济舱 2500"), (2686, "经济舱 2686"), (2686, "经济舱 同价"),
                 (3000, "经济舱 3000")]
        with patch("crawlers.ctrip_multi_city_fares._fare_rows", return_value=rows), \
                patch("crawlers.ctrip_multi_city_fares._priced_rows", return_value=seats), \
                patch("crawlers.ctrip_multi_city_fares.read_multi_city_rules",
                      side_effect=[({"no_free": True}, allowance), (allowance, allowance)]) as inspect:
            quotes = list(_pair_fares(popup, wait, card, control, self.url, self.route.segments, base.legs, 2686))
            self.assertEqual([quote.price for quote in quotes], [2686])
            self.assertEqual(inspect.call_count, 2)
            inspect.reset_mock()
            self.assertEqual(list(_pair_fares(popup, wait, card, control, self.url,
                                              self.route.segments, base.legs, 2499)), [])
            inspect.assert_not_called()

    def test_history_only_prioritizes_live_candidates_and_preserves_the_cold_prefix(self):
        base = parse_quote(CARD, self.route.segments, self.url)
        late, early = base.legs
        preferred = replace(late, flight_no="MU515", depart_time="10:05")
        missing = replace(late, flight_no="AB999")
        self.assertEqual(_prioritize([(2500, late), (2550, early), (2686, preferred)], 2,
                                      (missing, preferred, preferred)),
                         [preferred, late, early])
        with tempfile.TemporaryDirectory() as directory:
            health = HealthMonitor(PriceStorage(str(Path(directory) / "prices.db")))
            self.assertEqual(health.multi_city_hints(self.route), ())
            rule = {"confirmed": True, "weight_kg": 23, "additional_fee_cny": 0, "rule": "23 kg"}
            selected = replace(base, legs=(preferred, early), price_basis="selected_multicity_tax",
                               checked_baggage=(rule, rule))
            health.record("ctrip", self.route, self.route.segments[0].date, "",
                          FetchResult("ok", [base, selected]), run_id="123-1")
            self.assertEqual(health.multi_city_hints(self.route), ((preferred, early),))
            changed = replace(self.route, segments=(self.route.segments[0],
                                                   replace(self.route.segments[1], date="2099-02-23")))
            self.assertEqual(health.multi_city_hints(changed), ())

    def test_stalled_outbound_reselect_checks_access_before_reopening(self):
        page, wait, edit, reopen = Mock(), Mock(), Mock(), Mock()
        edit.count.return_value = 1
        wait.timeout.return_value = 1000
        wait.remaining_ms.return_value = 5000
        wait.until.side_effect = [None, True]
        with patch("crawlers.ctrip_multi_city_fares._has_list_action", return_value=False):
            self.assertTrue(_restore_outbound_list(page, wait, edit, reopen, lambda: False))
        wait.access.assert_called_once_with(1000)
        reopen.assert_called_once_with(1000)

        reopen.reset_mock()
        wait.until.side_effect = [None]
        wait.access.side_effect = FetchFailure("blocked", "verification_page")
        with patch("crawlers.ctrip_multi_city_fares._has_list_action", return_value=False), \
                self.assertRaises(FetchFailure):
            _restore_outbound_list(page, wait, edit, reopen, lambda: False)
        reopen.assert_not_called()

    def test_outbound_reselect_that_is_already_working_does_not_reopen(self):
        page, wait, edit, reopen = Mock(), Mock(), Mock(), Mock()
        edit.count.return_value = 1
        wait.until.return_value = True
        with patch("crawlers.ctrip_multi_city_fares._has_list_action", return_value=True):
            self.assertTrue(_restore_outbound_list(page, wait, edit, reopen, lambda: True))
        edit.click.assert_called_once()
        reopen.assert_not_called()

    def test_reselect_waits_for_cards_after_the_return_banner_disappears(self):
        page, wait, edit, reopen = Mock(), Mock(), Mock(), Mock()
        edit.count.return_value = 1
        stage = Mock(side_effect=[False, True, True])

        def poll(read, _seconds):
            self.assertFalse(read())
            self.assertFalse(read())
            return read()

        wait.until.side_effect = poll
        with patch("crawlers.ctrip_multi_city_fares._has_list_action", side_effect=[False, False, True]):
            self.assertTrue(_restore_outbound_list(page, wait, edit, reopen, stage))
        self.assertEqual(page.evaluate.call_count, 2)
        reopen.assert_not_called()

    def test_reselect_recognizes_the_action_when_stock_is_on_its_own_line(self):
        from crawlers.ctrip_multi_city_fares import _has_list_action

        page, cards = Mock(), Mock()
        cards.locator.return_value.all_inner_texts.return_value = ["选为第1程\n剩3张", "选为第1程\n余1张"]
        with patch("crawlers.ctrip_multi_city_fares._flight_cards", return_value=cards):
            self.assertTrue(_has_list_action(page, PICK_FIRST))
            self.assertFalse(_has_list_action(page, PICK_RETURN))

    def test_fare_scan_limits_recovery_when_successive_outbound_selections_stall(self):
        base = parse_quote(CARD, self.route.segments, self.url)
        page, check_context, reopen = Mock(), Mock(return_value="已选航程"), Mock()
        candidates = [(2500 + index, replace(base.legs[0], flight_no=f"MU80{index}"))
                      for index in range(4)]
        planned_reopens = []

        def restore(_page, _wait, _edit, recover, _first_stage):
            planned_reopens.append(recover is not None)
            if recover is None:
                return False
            recover(1000)
            return True

        with patch("crawlers.ctrip_multi_city_fares._cards", return_value=[object()]), \
                patch("crawlers.ctrip_multi_city_fares._ordered", return_value=candidates), \
                patch("crawlers.ctrip_multi_city_fares._has_list_action", return_value=False), \
                patch("crawlers.ctrip_multi_city_fares._reveal_cards", return_value=None), \
                patch("crawlers.ctrip_multi_city_fares._restore_outbound_list", side_effect=restore):
            result = read_fares(page, self.route.segments, self.url, check_context, base=base, reopen=reopen)
        self.assertEqual(result, [base])
        self.assertEqual(planned_reopens, [True, True, False])
        self.assertEqual(reopen.call_count, 2)

    def test_cloud_runner_exports_configured_baggage_ranking_without_session_data(self):
        root = Path(__file__).resolve().parents[1]
        config = load_config(root / "config.monitor.yaml")
        route = next(item for item in build_routes(config) if item.segments)
        self.assertEqual([(s.origin, s.destination, s.date) for s in route.segments],
                         [("SHA", "OSA", "2027-02-16"), ("FUK", "SHA", "2027-02-23")])
        self.assertTrue(route.checked_baggage_required)
        base = parse_quote(CARD, self.route.segments, self.url)
        allowance = {"confirmed": True, "pieces": 1, "additional_fee_cny": 0, "rule": "每人1件"}
        fare = replace(base, price=3300, price_basis="selected_multicity_tax",
                       checked_baggage=(allowance, allowance))
        state = encode_state({"cookies": [{"name": "cticket", "domain": ".ctrip.com",
                                          "value": "synthetic-session"}]})
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "prices.db"
            storage = PriceStorage(str(db))
            with patch.dict("os.environ", {SECRET_NAME: state, "FLIGHT_MONITOR_RUN_ID": "456-1",
                                           "FLIGHT_MONITOR_EXPORT_DIR": directory}), \
                    patch("core.multi_city.datetime") as clock, \
                    patch("core.itinerary_summary.datetime") as summary_clock, \
                    patch.object(CtripCrawler, "fetch", return_value=[]), \
                    patch.object(CtripCrawler, "fetch_multi_city", return_value=[base, fare]) as fetch:
                clock.now.return_value = datetime(2027, 1, 1)
                summary_clock.now.return_value = datetime(2027, 1, 1)
                make_job(config, self.logger, storage, Alerter(self.logger, storage=storage),
                         cloud=True, cloud_platform="ctrip")()
            fetch.assert_called_once_with(route.segments, checked_baggage=True)
            status, evidence = read_status(db, run_id="456-1")
            summary = actions_summary(status, "success")
            self.assertIn("¥3,300.00", summary)
            self.assertIn("每人1件", summary)
            self.assertNotIn("synthetic-session", json.dumps(evidence))
            self.assertNotIn("?", status["multi_city_quotes"][0]["ranked_with_checked_baggage"][0]["source_url"])
