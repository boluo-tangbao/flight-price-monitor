"""Real-browser fixtures for asynchronous fare controls and scoped rule surfaces."""
import logging
import os
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from playwright.sync_api import Error as BrowserError, Locator, sync_playwright

from core.baggage import baggage_total
from core.collection import collect, result_summary
from crawlers.ctrip_baggage import read_rules, text_rules
from crawlers.ctrip_fare_details import read_details
from crawlers.ctrip_roundtrip import check_access
from crawlers.fare_popups import DetailWait, FarePopup
from crawlers.fliggy_fare_details import RULE_LINK, _inspect_pair, _read_fare_rules
from test_ctrip_fare_details import quote


TRIP = ("SHA", "OSA", "2027-02-15", "2027-02-22")


class LocalRuleParserTests(unittest.TestCase):
    def test_city_order_with_repeated_dashes_and_airport_names(self):
        for outbound, inbound in [
                ("上海 —— 大阪", "大阪 —— 上海"),
                ("去程：上海浦东国际机场（PVG） -> 大阪关西机场", "大阪（关西）－－上海虹桥")]:
            with self.subTest(outbound=outbound):
                rules, reason = text_rules(f"{inbound}\n2027-02-22\n成人 托运：20公斤\n"
                                          f"{outbound}\n成人 托运：23公斤", "SHA", "OSA")
                self.assertIsNone(reason)
                self.assertEqual({k: v["weight_kg"] for k, v in rules.items()},
                                 {"inbound": 20, "outbound": 23})

    def test_unresolved_route_stops_previous_section(self):
        for heading in ("去程：大阪 —— 上海", "大阪 —— 东京", "大阪—东京—上海", "大阪 ↔ 上海"):
            with self.subTest(heading=heading):
                rules, reason = text_rules(f"上海 —— 大阪\n托运：20公斤\n{heading}\n托运：99公斤",
                                          "SHA", "OSA")
                self.assertEqual(reason, "rule_direction_missing")
                self.assertEqual({k: v["weight_kg"] for k, v in rules.items()}, {"outbound": 20})

    def test_direction_conflict_and_unrecognised_format(self):
        rules, reason = text_rules("""行李规定
            返程（大阪 → 上海）
            成人
            托运行李：
            1 件， 每件 20 公斤
            婴儿
            托运：99公斤
            去程：上海－大阪
            成人 托运：总重20公斤
            成人 托运：总重23公斤""", "SHA", "OSA")
        self.assertEqual({leg: rule["weight_kg"] for leg, rule in rules.items()}, {"inbound": 20})
        self.assertEqual(reason, "rule_conflict")
        rules, reason = text_rules("上海—大阪\n托运：按出票地政策，可能是20公斤", "SHA", "OSA")
        self.assertEqual((rules, reason), ({}, "rule_format_unsupported"))


CTRIP_HTML = """
<main><div id=out>9C6575 A320<br>¥2500起<br>往返含税价<br><i>正在加载</i></div>
<div id=returns></div></main>
<div id=tooltip hidden style="position:absolute;left:350px;top:8px;white-space:pre-line"></div>
<style>#refund { display:none } #tooltip:not([hidden]) + #refund { display:table }</style>
<table id=refund style="position:absolute;left:620px;top:8px"><tr><th>
<div class="tooltip-tab"><a class=current>上海 — 大阪</a> <a>大阪 — 上海</a></div>
</th></tr><tr><td>起飞前　成人：不得退票和退税</td></tr></table>
<div hidden aria-hidden=true>行李规定 上海—大阪
托运：总重99公斤
大阪—上海
托运：总重99公斤</div>
"""


CTRIP_UI = r"""opts => {
    const out = document.querySelector('#out');
    const tooltip = document.querySelector('#tooltip');
    window.opened = [];
    window.actions = [];
    let closing;
    setTimeout(() => {
        out.innerHTML = '<div class="flight-box"><div>9C6575 A320</div><div>¥2500起</div><div>往返含税价</div>' +
            '<button disabled>选为去程</button></div>';
        const choose = out.querySelector('button');
        setTimeout(() => choose.disabled = false, 170);
        choose.onclick = () => {
            window.actions.push('outbound');
            out.remove();
            setTimeout(() => {
                const container = document.querySelector('#returns');
                if (opts.empty) {
                    container.innerText = '未找到符合条件的航班。';
                    return;
                }
                const pairs = opts.pairs || [['NH416', [2542, 2580]], ['MM079', [2700]]];
                for (const [flight, fares] of pairs) {
                    const holder = document.createElement('div');
                    const identity = '<div>' + flight + ' A320</div><div>¥' + fares[0] + '起</div><div>往返含税价</div>';
                    holder.innerHTML = '<div class="flight-box">' + identity + '<button>订票</button></div>';
                    container.append(holder);
                    const open = holder.querySelector('button');
                    open.disabled = flight === opts.disabled;
                    open.onclick = () => {
                        window.actions.push(flight);
                        holder.innerHTML = '<div class="flight-box">' + identity + '<button>收起</button></div>';
                        setTimeout(() => {
                            const panel = document.createElement('div');
                            panel.className = 'flight-seats';
                            holder.append(panel);
                            for (const fare of fares) {
                                const row = document.createElement('div');
                                row.className = 'seat-row';
                                row.innerHTML = '<div>经济舱</div><button>行李规定</button><div>¥' + fare + '</div>' +
                                    '<button onclick="throw Error(\'booking\')">预订</button>';
                                panel.append(row);
                                const link = row.querySelector('button');
                                if (opts.hiddenRuleCopy === fare) {
                                    const copy = link.cloneNode(true);
                                    copy.hidden = true;
                                    row.append(copy);
                                }
                                link.onmouseenter = () => {
                                    window.opened.push(fare);
                                    if (opts.extraPopup === fare &&
                                        (opts.persistentExtra || window.opened.filter(x => x === fare).length === 1)) {
                                        const extra = document.createElement('div');
                                        extra.setAttribute('role', 'tooltip');
                                        extra.innerText = '行李规定\n上海—大阪\n托运：99公斤\n大阪—上海\n托运：99公斤';
                                        document.body.append(extra);
                                        link.addEventListener('mouseleave', () => extra.remove(), {once:true});
                                    }
                                    if (fare === opts.replaceRuleOnHover) {
                                        if (opts.latePromotion) {
                                            for (const fareRow of panel.querySelectorAll('.seat-row')) {
                                                const cabin = fareRow.firstElementChild;
                                                cabin.insertAdjacentText('beforeend', '赠外币兑换券');
                                            }
                                        }
                                        const replacement = link.cloneNode();
                                        replacement.textContent = link.textContent;
                                        if (opts.keepRuleSurface) {
                                            tooltip.innerText = '行李规定\n上海 —— 大阪\n托运：20公斤\n大阪 —— 上海\n托运：23公斤';
                                            tooltip.hidden = false;
                                            replacement.onmouseenter = () => tooltip.hidden = false;
                                            document.addEventListener('mousemove', event => {
                                                if (!event.clientX && !event.clientY) tooltip.hidden = true;
                                            });
                                        }
                                        replacement.onclick = () => {
                                            tooltip.hidden = false;
                                            tooltip.innerText = '行李规定\n上海—大阪\n托运：20公斤\n大阪—上海\n托运：23公斤';
                                        };
                                        replacement.onmouseleave = () => tooltip.hidden = true;
                                        link.replaceWith(replacement);
                                        return;
                                    }
                                    if (fare === opts.verify) {
                                        document.querySelector('main').insertAdjacentHTML('afterbegin','<p>请完成安全验证</p>');
                                        return;
                                    }
                                    if (fare === opts.noPopup) return;
                                    clearTimeout(closing);
                                    tooltip.hidden = false;
                                    if (opts.mode === 'tabs') {
                                        tooltip.innerHTML = '<table><tr><th><div class="tooltip-tab"><a class="current">' +
                                            '上海 —— 大阪</a> <a>大阪 —— 上海</a></div></th></tr>' +
                                            '<tr><td><table><tr><td class="caption">成人</td>' +
                                            '<td class="luggage-type">托运：20公斤</td></tr></table></td></tr></table>';
                                        const [first, second] = tooltip.querySelectorAll('a');
                                        second.onclick = () => {
                                            first.className = '';
                                            second.className = 'current';
                                            if (!opts.staleTab) setTimeout(() =>
                                                tooltip.querySelector('.luggage-type').innerText = '托运：23公斤', 310);
                                        };
                                    } else if (opts.mode === 'table' || opts.mode === 'table_shared') {
                                        const rows = weight => '<table><tr><td class="caption" rowspan="2">成人</td>' +
                                            '<td class="luggage-type">手提：7公斤</td></tr>' +
                                            '<tr><td class="luggage-type">托运：' + weight + '公斤</td></tr>' +
                                            '<tr><td class="caption">儿童</td><td class="luggage-type">托运：99公斤</td></tr></table>';
                                        if (opts.mode === 'table_shared') {
                                            tooltip.innerHTML = '<table><tr><th>行李规定</th>' +
                                                '<td class="sub-tit">大阪 —— 上海<br>上海 —— 大阪</td><td class="sub-table">' +
                                                rows(20) + '</td></tr></table>';
                                            return;
                                        }
                                        const header = '<table><tr><th rowspan="2">行李规定</th>' +
                                            '<td class="sub-tit">大阪—上海</td><td class="sub-table">' + rows(23) + '</td></tr>';
                                        tooltip.innerHTML = header + '</table>';
                                        setTimeout(() => tooltip.innerHTML = header +
                                            '<tr><td class="sub-tit">上海—大阪</td><td class="sub-table">' +
                                            rows(20) + '</td></tr></table>', 270);
                                    } else {
                                        tooltip.innerText = '行李规定\n上海 — 大阪\n成人\n手提：99公斤\n托运：20公斤\n' +
                                            '儿童\n托运：77公斤\n' + '附注'.repeat(opts.padding || 0) +
                                            '\n大阪 — 上海\n成人\n托运行李：' + (opts.inbound || '23公斤');
                                    }
                                };
                                link.onmouseleave = event => {
                                    if (tooltip.contains(event.relatedTarget) || opts.mode === 'tabs' || opts.sticky) return;
                                    closing = setTimeout(() => tooltip.hidden = true, 190);
                                };
                            }
                        }, 110);
                    };
                }
            }, 100);
        };
    }, opts.delay || 130);
}"""


FLIGGY_UI = r"""opts => {
    const tooltip = document.querySelector('#tooltip');
    const grid = (direction, kg) => '<table><tr><th></th><th>乘客类型</th><th>行李类型</th><th>行李规则</th></tr>' +
        '<tr><td rowspan="3">' + direction + '</td><td rowspan="2">成人</td><td>手提行李</td><td>99件</td></tr>' +
        '<tr><td>托运行李</td><td>可免费托运的重量：' + kg + 'KG</td></tr>' +
        '<tr><td>婴儿</td><td>托运行李</td><td>可免费托运的重量：99KG</td></tr></table>';
    let closing;
    window.opened = [];
    const markup = () => '<h3>行李额说明</h3>' + grid('大阪 - 上海', 23);
    for (const link of document.querySelectorAll('button')) {
        link.onmouseenter = () => {
            window.opened.push(link.id);
            clearTimeout(closing);
            tooltip.hidden = false;
            if (opts.reuse && window.opened.length > 1) return;
            tooltip.innerHTML = markup();
            setTimeout(() => tooltip.insertAdjacentHTML('beforeend', grid('上海 - 大阪', 20)), 230);
        };
        link.onmouseleave = () => {
            if (!opts.sticky) closing = setTimeout(() => tooltip.hidden = true, 190);
        };
    }
}"""


@unittest.skipUnless(os.environ.get("RUN_OFFLINE_BROWSER_CHECK") == "1", "opt-in Chromium fixture")
class BrowserPopupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch(
            proxy={"server": "http://127.0.0.1:9"}, args=["--disable-background-networking"])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route("**/*", lambda route: route.abort())

    def ctrip(self, **options):
        self.page.set_content(CTRIP_HTML)
        self.page.evaluate(CTRIP_UI, options)
        crawler = SimpleNamespace(name="ctrip", logger=logging.getLogger("offline-ctrip-stability"),
                                  fetch_round_trip=lambda *_: read_details(
                                      self.page, [quote(2500)], check_access, {"expanded_return_options": 0}))
        return collect(crawler, *TRIP)

    def fliggy(self, **options):
        self.page.set_content("""<article>去程 经济舱<br>返程 经济舱<br>往返含税总价 ¥2724<br>
          <button id=first>退改签规则及行李额</button></article>
          <article>去程 经济舱<br>返程 经济舱<br>往返含税总价 ¥2831<br>
          <button id=second>退改签规则及行李额</button></article>
          <div id=tooltip hidden style="position:absolute;left:350px;top:8px"></div>
          <div hidden><h3>行李额说明</h3>乘客类型 托运行李 无免费托运</div>""")
        self.page.evaluate(FLIGGY_UI, options)
        itinerary = (*TRIP, "上海", "大阪", "about:blank")
        deadline = monotonic() + 12
        reader = FarePopup(self.page, DetailWait(self.page, deadline, lambda _: None), "fliggy")
        diagnostics = dict(fare_cards_seen=0, fare_cards_price_unverified=0, baggage_hovers=0, fare_cards=[])
        crawler = SimpleNamespace(name="fliggy", logger=logging.getLogger("offline-fliggy-stability"),
                                  fetch_round_trip=lambda *_: list(_inspect_pair(
                                      self.page, itinerary, ("NH976", "MM079"), True,
                                      self.page.get_by_text(RULE_LINK), reader, diagnostics)))
        return collect(crawler, *TRIP)

    @staticmethod
    def specific(result):
        return [q for q in result.prices if "selected_round_trip_tax" in q.price_basis]

    def test_ctrip_late_controls_replaced_cards_and_delayed_split_tables(self):
        result = self.ctrip(mode="table")
        self.assertEqual((result.status, result.evidence), ("ok", ""))
        self.assertEqual(self.page.evaluate("window.actions"), ["outbound", "NH416", "MM079"])
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [2542, 2580, 2700])
        for fare in self.specific(result):
            self.assertEqual([fare.baggage_offer[leg]["weight_kg"] for leg in ("outbound", "inbound")], [20, 23])

    def test_ctrip_tab_active_before_contents_change(self):
        result = self.ctrip(mode="tabs", pairs=[["NH416", [2542]]])
        fare = self.specific(result)[0]
        self.assertEqual(result.status, "ok", result.evidence)
        self.assertEqual(fare.baggage_offer["outbound"]["weight_kg"], 20)
        self.assertEqual(fare.baggage_offer["inbound"]["weight_kg"], 23)

    def test_ctrip_shared_direction_cell_reads_both_directions(self):
        result = self.ctrip(mode="table_shared", pairs=[["NH416", [2542]]])
        self.assertEqual(result.status, "ok", result.evidence)
        self.assertEqual([self.specific(result)[0].baggage_offer[leg]["weight_kg"]
                          for leg in ("outbound", "inbound")], [20, 20])

    def test_ctrip_unupdated_tab_preserves_only_verified_direction(self):
        with patch("crawlers.ctrip_baggage.RULE_SECONDS", 0.65):
            result = self.ctrip(mode="tabs", staleTab=True, pairs=[["NH416", [2542]]])
        self.assertEqual(result.evidence, "direction_content_not_ready")
        self.assertNotIn("inbound", self.specific(result)[0].baggage_offer)

    def test_ctrip_long_text_is_complete_but_over_cap_is_pending(self):
        for padding, reason in ((900, ""), (9000, "rule_text_limit_exceeded")):
            with self.subTest(padding=padding):
                result = self.ctrip(padding=padding, pairs=[["NH416", [2542]]])
                self.assertEqual(result.evidence, reason)
                self.assertEqual(baggage_total(self.specific(result)[0]), None if reason else 2542)

    def test_ctrip_single_expansion_timeout_still_reads_next_pair(self):
        with patch("crawlers.ctrip_fare_details.EXPAND_SECONDS", 0.55):
            result = self.ctrip(disabled="NH416")
        self.assertEqual((result.status, result.evidence), ("timeout", "fare_details_expand_return_timeout"))
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [2700])
        self.assertTrue(any(q.return_flight_no == "NH416" for q in result.prices))

    def test_ctrip_missing_popup_skips_only_that_fare(self):
        with patch("crawlers.fare_popups.OPEN_SECONDS", 0.45):
            result = self.ctrip(noPopup=2542)
        self.assertEqual(result.evidence, "current_popup_missing")
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [None, 2580, 2700])

    def test_ctrip_rechecks_same_return_and_visible_fare_control(self):
        pairs = [["FM822", [2733, 2925]], ["MU8650", [2733, 2925]], ["MU516", [3019, 3211]]]
        for persistent in (False, True):
            with self.subTest(persistent=persistent), patch("crawlers.fare_popups.OPEN_SECONDS", 0.7):
                result = self.ctrip(pairs=pairs, extraPopup=3019,
                                    hiddenRuleCopy=3211, persistentExtra=persistent)
            fares = self.specific(result)
            self.assertEqual([(q.return_flight_no, q.price) for q in fares],
                             [(flight, price) for flight, prices in pairs for price in prices])
            self.assertEqual([baggage_total(q) for q in fares],
                             [2733, 2925, 2733, 2925, None if persistent else 3019, 3211])
            self.assertEqual(result.status, "parse_error" if persistent else "ok")
            self.assertEqual(result.coverage["state"], "complete")
            self.assertEqual(result.coverage["actual"]["pairs_scanned"], 3)
            self.assertEqual(result.coverage["actual"]["fares_scanned"], 6)
            self.assertEqual(self.page.evaluate("window.opened"), [2733, 2925, 2733, 2925, 3019, 3019, 3211])
            event = next(e for e in result.diagnostics["events"] if e.get("price_cny") == 3019)
            self.assertEqual(event["popup_retries"], 1)
            if not persistent:
                self.assertEqual(fares[4].baggage_offer["outbound"]["weight_kg"], 20)

    def test_ambiguous_rule_element_keeps_ticket_and_continues_on_both_platforms(self):
        for collect_fares, target, reader, totals in (
                (self.ctrip, "crawlers.ctrip_fare_details.read_rules", read_rules, [None, 2580, 2700]),
                (self.fliggy, "crawlers.fliggy_fare_details._read_fare_rules", _read_fare_rules, [None, 2831])):
            with self.subTest(target=target), patch(target) as mocked:
                def read(*args):
                    if mocked.call_count == 1:
                        raise BrowserError("Locator.evaluate: strict mode violation: resolved to 2 elements")
                    return reader(*args)

                mocked.side_effect = read
                result = collect_fares()
                self.assertEqual([baggage_total(q) for q in self.specific(result)], totals)
                self.assertTrue(any(e.get("reason") == "rule_control_ambiguous"
                                    for e in result.diagnostics["events"]))

    def test_ctrip_replaced_rule_control_is_rebound_before_click(self):
        with patch("crawlers.fare_popups.OPEN_SECONDS", 0.45):
            result = self.ctrip(replaceRuleOnHover=2542, latePromotion=True)
        self.assertEqual((result.status, result.evidence), ("ok", ""))
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [2542, 2580, 2700])

    def test_ctrip_reopens_same_fare_when_control_detaches_after_opening(self):
        with patch("crawlers.fare_popups.OPEN_SECONDS", 0.45):
            result = self.ctrip(replaceRuleOnHover=2542, keepRuleSurface=True, pairs=[["FM822", [2542]]])
        self.assertEqual(result.status, "ok", result.evidence)
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [2542])
        self.assertTrue(any(e.get("popup_retries") == 1 for e in result.diagnostics["events"]))

    def test_ctrip_fare_row_refresh_during_handle_resolution(self):
        pairs = [["FM822", [2733, 2925]], ["MU8650", [2733, 2925]], ["MU226", [3019, 3211]]]
        resolve_handle = Locator.element_handle

        def refresh_panel(locator, **kwargs):
            handle = resolve_handle(locator, **kwargs)
            handle.evaluate("""control => {
                const panel = control.closest('.flight-seats');
                if (!panel || panel.dataset.revised) return;
                panel.dataset.revised = '1';
                const flight = panel.parentNode.querySelector('.flight-box').innerText.split(' ')[0];
                const row = panel.querySelectorAll('.seat-row')[flight === 'FM822' ? 0 : 1];
                row.insertAdjacentHTML('beforeend', '<div>剩余座位有限</div>');
            }""")
            return handle

        with patch.object(Locator, "element_handle", refresh_panel):
            result = self.ctrip(pairs=pairs)
        self.assertEqual(result.status, "ok", result.evidence)
        fares = self.specific(result)
        self.assertEqual([(q.return_flight_no, baggage_total(q)) for q in fares],
                         [(flight, price) for flight, prices in pairs for price in prices])
        events = [e for e in result.diagnostics["events"] if e["stage"] == "read_checked_baggage"]
        self.assertEqual([(e["return_flight_no"], e["price_cny"]) for e in events
                          if e["fare_control_match"] == "refreshed"],
                         [("FM822", 2733), ("MU8650", 2925), ("MU226", 3211)])

    def test_ctrip_unreadable_or_conflicting_direction_stays_pending(self):
        for content, reason in (("额度以旅客票面为准 20公斤", "rule_format_unsupported"),
                                ("20公斤\n托运：23公斤", "rule_conflict")):
            with self.subTest(reason=reason), patch("crawlers.ctrip_baggage.RULE_SECONDS", 0.9):
                result = self.ctrip(inbound=content, pairs=[["NH416", [2542]]])
            self.assertEqual(result.evidence, reason)
            self.assertNotIn("inbound", self.specific(result)[0].baggage_offer)
            self.assertIn("outbound", self.specific(result)[0].baggage_offer)

    def test_ctrip_total_budget_and_interrupted_popup_keep_quotes(self):
        with patch("crawlers.ctrip_fare_details.DETAIL_SECONDS", 0.28):
            started = monotonic()
            result = self.ctrip(delay=1500)
            self.assertLess(monotonic() - started, 1.15)
        self.assertEqual((result.status, result.evidence), ("timeout", "fare_details_outbound_card_loading_timeout"))
        interrupted = self.ctrip(verify=2580)
        fares = self.specific(interrupted)
        self.assertEqual(interrupted.status, "blocked")
        self.assertEqual([baggage_total(q) for q in fares], [2542, None])
        self.assertEqual(result_summary(interrupted, "ctrip", *TRIP)["execution"], "partial")
        self.assertEqual(self.page.evaluate("window.actions"), ["outbound", "NH416"])

    def test_ctrip_explicit_empty_return_retains_earlier_list_quote(self):
        result = self.ctrip(empty=True)
        self.assertEqual((result.status, result.evidence), ("parse_error", "fare_details_explicit_no_results"))
        self.assertEqual([q.price for q in result.prices], [2500])

    def test_fliggy_identical_rules_are_read_after_actual_close(self):
        result = self.fliggy()
        self.assertEqual([baggage_total(q) for q in self.specific(result)], [2724, 2831])
        self.assertEqual(self.page.evaluate("window.opened"), ["first", "second"])
        self.assertEqual(result_summary(result, "fliggy", *TRIP)["data"]["both_legs_verified"], 2)

    def test_popup_reader_survives_navigation_between_flight_pairs(self):
        for kind, label in (("ctrip", "行李规定"), ("fliggy", "行李额说明")):
            with self.subTest(platform=kind):
                reader = FarePopup(self.page, DetailWait(self.page, monotonic() + 12, lambda _: None), kind)
                for pair, kg in enumerate((20, 20, 23)):
                    self.page.goto(f"data:text/html,<title>{kind}{pair}</title>")
                    self.page.set_content(f'<button onmouseenter="tip.hidden=false">规则</button>'
                                          f'<div id=tip role=tooltip hidden><h3>{label}</h3>'
                                          f'成人 托运行李：{kg}公斤</div>')
                    self.assertIsNone(reader.open(self.page.get_by_role("button")))
                    self.assertIn(f"{kg}公斤", reader.text(reader.current()))

    def test_fliggy_sticky_or_reused_unchanged_tooltip_never_crosses_fares(self):
        for opts, reason, opened in (({"sticky": True}, "previous_popup_not_closed", ["first"]),
                                     ({"reuse": True}, "popup_ownership_unconfirmed", ["first", "second"])):
            with self.subTest(opts=opts), patch("crawlers.fare_popups.CLOSE_SECONDS", 0.65), \
                    patch("crawlers.fare_popups.OPEN_SECONDS", 0.65):
                result = self.fliggy(**opts)
            self.assertEqual([baggage_total(q) for q in self.specific(result)], [2724, None])
            self.assertEqual(self.page.evaluate("window.opened"), opened)
            issue = next(event for event in result.diagnostics["events"] if event.get("price_cny") == 2831)
            self.assertEqual(issue["reason"], reason)
