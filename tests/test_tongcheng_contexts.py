"""Cookie, storage and wire observations from bounded local Tongcheng fixtures."""
from contextlib import nullcontext
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import BrowserType, sync_playwright
import yaml

from core.collection import collect
from crawlers.tongcheng_diagnostics import classify_406, install_list_evidence
from crawlers.tongcheng_pc import TongchengDesktop
from crawlers.tongcheng_roundtrip import fetch_round_trip
from crawlers.tongcheng_upstream.browser import BaseCrawler
from main import main


SEARCH = "https://www.ly.com/iflight/book1.html"
LISTING = "https://www.ly.com/miflightapi/ts/list"


def cookie(name, domain=".ly.com", path="/", expires=-1):
    return {"name": name, "value": "synthetic-cookie", "domain": domain, "path": path,
            "expires": expires, "httpOnly": True, "secure": True, "sameSite": "Lax"}


class EvidenceTests(unittest.TestCase):
    def test_406_variants_and_safe_fields(self):
        cases = (
            ("text/html", "<p>Not acceptable</p>", "html_error", None),
            ("text/html", "<script>安全验证</script><p>Not acceptable</p>", "html_error", None),
            ("text/html", "<main>请完成人机验证</main>", "verification_html", None),
            ("text/html", "<main>请输入手机号</main>", "login_html", None),
            ("text/html", "", "empty", None),
            ("application/json", '{"error":"private-value"}', "unexpected_json", None),
            ("application/json", '{"code":444,"msg":"private-value"}', "business_rejection_json", 444),
            ("application/json", '{"code":"private-value"}', "unexpected_json", None),
            ("application/json", "{", "invalid_json", None),
        )
        for mime, body, category, code in cases:
            with self.subTest(category=category):
                payload = body.encode()
                record = classify_406(Mock(headers={}, body=lambda: payload),
                                      {"content_type": mime, "content_length": len(payload)})
                self.assertEqual((record["body_category"], record.get("business_code")), (category, code))
                self.assertNotIn("private-value", json.dumps(record))
        response = Mock(headers={"content-encoding": "gzip"})
        self.assertEqual(classify_406(response, {"content_type": "text/html", "content_length": 40})
                         ["body_category"], "body_not_inspected")
        response.body.assert_not_called()
        response = Mock(headers={}, body=lambda: b"<p>fixture</p>")
        req = Mock(sizes=lambda: {"responseBodySize": 14})
        self.assertEqual(classify_406(response, {"content_type": "text/html"}, req)["body_category"],
                         "html_error")

    def test_observer_failure_and_sensitive_headers_are_contained(self):
        listeners = {}
        page = Mock()
        page.on.side_effect = listeners.__setitem__
        diagnostics = {}
        install_list_evidence(page, diagnostics)
        request = Mock(url=LISTING + "?token=private-url", method="POST", resource_type="xhr",
                       failure="net::ERR_FAILED private")
        request.header_value.return_value = "cnUser=private-value; unrelated=private-cookie"
        request.response.return_value = Mock(status=406, headers={
            "content-type": "text/html; private-param", "content-length": "0",
            "retry-after": "10", "set-cookie": "private-cookie",
        }, body=lambda: b"")
        listeners["requestfinished"](request)
        listeners["requestfailed"](request)
        request.response.side_effect = ValueError("private-exception")
        listeners["requestfinished"](request)
        self.assertEqual(len(diagnostics["list_network_evidence"]), 1)
        self.assertEqual(diagnostics["list_network_evidence"][0]["auth_cookie_names_sent"], ["cnUser"])
        self.assertNotIn("private", json.dumps(diagnostics))

    def test_cloud_display_mode_preserves_verification_stop(self):
        with tempfile.TemporaryDirectory() as root:
            crawler = SimpleNamespace(config={"headless": True}, user_data_root=root,
                                      cloud_storage_state={"cookies": [], "origins": []},
                                      logger=logging.getLogger("display-test"))
            for mode in ("true", "false"):
                with self.subTest(mode=mode), patch.dict(os.environ, TONGCHENG_PREVIEW_HEADED=mode):
                    worker = TongchengDesktop(crawler)
                    self.assertEqual(worker.headless, mode == "false")
                    self.assertTrue(worker.stop_on_access)
                    self.assertFalse(worker.manual_verification)

    def test_only_tongcheng_preview_can_select_context_and_uses_isolated_history(self):
        workflow = yaml.load(Path(".github/workflows/monitor.yml").read_text(encoding="utf-8"),
                             Loader=yaml.BaseLoader)
        input_spec = workflow["on"]["workflow_dispatch"]["inputs"]["preview_tongcheng_context"]
        self.assertEqual(input_spec["options"], ["persistent", "ephemeral"])
        self.assertEqual(input_spec["default"], "persistent")
        headed = workflow["on"]["workflow_dispatch"]["inputs"]["preview_tongcheng_headed"]
        self.assertEqual((headed["type"], headed["default"]), ("boolean", "false"))
        steps = workflow["jobs"]["monitor"]["steps"]
        run = next(step for step in steps if step.get("id") == "collect")
        self.assertIn("env.PREVIEW_PLATFORM == 'tongcheng' && inputs.preview_tongcheng_headed == true",
                      run["env"]["TONGCHENG_PREVIEW_HEADED"])
        self.assertEqual(set(workflow["on"]["workflow_dispatch"]["inputs"]["preview_platform"]["options"]),
                         {"all", "ctrip", "fliggy", "tongcheng"})
        self.assertIn("inputs.preview_comparison == true && inputs.preview_platform || 'all'",
                      workflow["jobs"]["monitor"]["env"]["PREVIEW_PLATFORM"])
        preview, formal = run["run"].rsplit("else", 1)
        self.assertIn('--preview-db "$preview_db"', preview)
        self.assertIn('--cloud-platform "$PREVIEW_PLATFORM"', preview)
        self.assertIn('if [ "$PREVIEW_PLATFORM" = "tongcheng" ]; then', preview)
        self.assertNotIn("TONGCHENG_PERSISTENT_PROFILE", formal)
        self.assertIn("xvfb-run -a python", preview)
        self.assertIn("config.roundtrip.example.yaml", preview)
        self.assertIn("main.py -c config.monitor.yaml --once --cloud", formal)
        self.assertNotIn("--compare", formal)
        self.assertTrue(all("inputs.preview_comparison != true" in step["if"] for step in steps
                            if step.get("uses", "").startswith("actions/cache/")))
        cfg = {"output": {"db_path": "data/prices.db"}}
        for platform in ("ctrip", "fliggy", "tongcheng"):
            argv = ["main.py", "-c", "config.roundtrip.example.yaml", "--once", "--compare", "--cloud",
                    "--cloud-platform", platform]
            with self.subTest(platform=platform), patch("sys.argv", argv), patch("main.load_config", return_value=cfg), \
                    patch("main.setup_logger"), patch("main.PriceStorage") as storage, \
                    patch("main.build_notifier") as notifier, patch("main.make_job") as make_job:
                main()
                self.assertEqual(Path(storage.call_args.args[0]), Path(f"data/{platform}-preview/prices.db"))
                self.assertEqual(make_job.call_args.kwargs["cloud_platform"], platform)
                notifier.assert_not_called()


@unittest.skipUnless(os.environ.get("RUN_TONGCHENG_CONTEXT_BROWSER") == "1", "isolated Chromium fixture")
class ContextBrowserTests(unittest.TestCase):
    def test_manual_handoff_checks_live_surfaces_and_original_search(self):
        trip = ("SHA", "OSA", "2027-02-15", "2027-02-22")
        search = TongchengDesktop._intl_rt_url(TongchengDesktop, *trip)
        challenge = "https://www.ly.com/antispider_v2/as/capshow?token=private-fixture"
        prefix = """
          const list = () => fetch('/miflightapi/ts/list', {method: 'POST'});
          const challenge = %s;
          const search = %s;
        """ % (json.dumps(challenge), json.dumps(search))
        actions = {
            "main_page": "location.href = challenge;",
            "popup": "window.open(challenge, 'verify');",
            "iframe": """
                const frame = document.createElement('iframe');
                frame.src = challenge;
                document.body.append(frame);
            """,
        }
        complete = {
            "main_page": "history.replaceState(null, '', search); document.body.textContent = '航班'; list();",
            "popup": "opener.postMessage('verified', location.origin); close();",
            "iframe": "parent.postMessage('verified', location.origin);",
        }
        scenarios = [
            ("main_page", "complete", "list_resumed"),
            ("popup", "complete", "list_resumed"),
            ("iframe", "complete", "list_resumed"),
            ("iframe", "confirm", "timed_out"),
            ("main_page", "lose-search", "search_context_lost"),
            ("popup", "cancel", "cancelled"),
        ]
        with sync_playwright() as playwright, tempfile.TemporaryDirectory() as root:
            engine = playwright.chromium.launch(proxy={"server": "http://127.0.0.1:9"})
            try:
                for surface, operation, outcome in scenarios:
                    with self.subTest(surface=surface, operation=operation), engine.new_context() as ctx:
                        requests = []
                        logs = []
                        logger = logging.Logger("fixture")
                        fixture = SimpleNamespace(name="tongcheng", user_data_root=root, logger=logger,
                            config={"headless": False, "tongcheng_wait_for_verification": True,
                                    "tongcheng_verification_timeout_seconds": 2})
                        fixture.fetch_round_trip = lambda *args: fetch_round_trip(fixture, *args)
                        parent_script = """
                            addEventListener('message', event => {
                              if (event.data === 'verified') document.querySelector('iframe')?.remove();
                              list();
                            });
                            list().then(response => response.json()).then(() => setTimeout(() => {
                              %s
                            }, 90));
                        """ % actions[surface]
                        challenge_body = """
                            <main>请完成安全验证</main>
                            <button onclick="confirmFixture()">我已完成</button>
                            <script>%s
                              function confirmFixture() { %s }
                            </script>
                        """ % (prefix, {
                            "complete": complete[surface],
                            "lose-search": "history.replaceState(null, '', '/iflight/book1.html'); "
                                           "document.body.textContent = '航班'; list();",
                            "confirm": "parent.postMessage('confirmed', location.origin);",
                            "cancel": "",
                        }[operation])

                        def serve(route):
                            url = route.request.url
                            requests.append(url)
                            if url == search:
                                route.fulfill(content_type="text/html; charset=utf-8",
                                    body="<body>航班</body><script>" + prefix + parent_script + "</script>")
                            elif url == challenge:
                                route.fulfill(content_type="text/html; charset=utf-8", body=challenge_body)
                            elif url == LISTING:
                                fresh = requests.count(LISTING) > 1
                                route.fulfill(json={"data": {"res": [
                                    {"lng": "NH976_20270215|NH973_20270222", "tp": 2300 if fresh else 2450}
                                ], "done": int(fresh)}})
                            else:
                                route.abort()

                        class Operator(logging.Handler):
                            def emit(self, record):
                                if not getattr(record, "tongcheng_manual_verification_prompt", False):
                                    return
                                logs.append(record.getMessage())
                                if len(logs) != 1:
                                    return
                                search_page = ctx.pages[0]
                                self_fixture.assertFalse(search_page.is_closed())
                                self_fixture.assertIs(search_page.context, ctx)
                                if operation == "cancel":
                                    self_fixture.assertEqual(len(ctx.pages), 2)
                                    raise KeyboardInterrupt()
                                control = (ctx.pages[1] if surface == "popup" else
                                           search_page.frame(url=challenge) if surface == "iframe" else search_page)
                                control.get_by_role("button", name="我已完成").click(timeout=750)

                        self_fixture = self
                        logger.addHandler(Operator())
                        ctx.route("**/*", serve)
                        with patch.object(BaseCrawler, "browser", return_value=nullcontext(ctx)):
                            result = collect(fixture, *trip)
                        summary = fixture.round_trip_diagnostics
                        self.assertEqual(summary["verification_outcome"], outcome,
                                         (logs, summary["verification_observations"]))
                        self.assertEqual(result.status, "ok" if operation == "complete" else "blocked")
                        self.assertEqual([quote.price for quote in result.prices],
                                         [2300 if operation in ("complete", "confirm") else 2450])
                        self.assertEqual(requests.count(search), 1)
                        self.assertTrue(logs)
                        self.assertIn(surface, {event["surface"] for event in summary["verification_observations"]})
                        self.assertNotIn("private-fixture", json.dumps([summary, result.diagnostics, logs]))
            finally:
                engine.close()

    def test_cloud_preview_passively_observes_late_frame_and_stops(self):
        from core.collection import FetchFailure
        from crawlers.tongcheng_roundtrip import cloud_report_diagnostics

        verification = "https://www.ly.com/antispider_v2/as/capshow"
        with tempfile.TemporaryDirectory() as root, sync_playwright() as playwright, patch.dict(
                os.environ, TONGCHENG_PREVIEW_OBSERVE="true"), patch(
                "crawlers.tongcheng_pc.PREVIEW_OBSERVATION_SECONDS", 1):
            crawler = SimpleNamespace(config={}, user_data_root=root, cloud_storage_state={},
                                      logger=logging.getLogger("observation-test"))
            worker = TongchengDesktop(crawler)
            engine = playwright.chromium.launch(proxy={"server": "http://127.0.0.1:9"})
            try:
                context = engine.new_context()
                context.route("**/*", lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8", body="<button>安全验证</button>")
                    if route.request.url == verification else route.abort())
                page = context.new_page()
                worker._last_page = page
                worker._watch_verification_page(page)
                page.set_content("<body></body>")
                page.evaluate("""url => setTimeout(() => {
                    const frame = document.createElement('iframe');
                    frame.src = url;
                    document.body.appendChild(frame);
                }, 150)""", verification)
                worker.note_list_verification({"host": "www.ly.com", "path": "/antispider_v2/as/capshow"})
                with self.assertRaises(FetchFailure) as stopped:
                    worker.check_verification(page)
                self.assertEqual(stopped.exception.status, "blocked")
                window = cloud_report_diagnostics(worker.diagnostics)["verification_window"]
                self.assertEqual(window["result"], "elapsed")
                for key in ("document_ready_on", "prompt_text_observed_on", "control_observed_on"):
                    self.assertEqual(window[key], "iframe")
            finally:
                engine.close()

    def test_verification_hook_observes_a_later_list_without_reloading(self):
        trip = ("SHA", "OSA", "2027-02-15", "2027-02-22")
        search = TongchengDesktop._intl_rt_url(TongchengDesktop, *trip)
        offer = {"data": {"res": [{"lng": "NH976_20270215|NH973_20270222", "tp": 2450}], "done": 1}}
        requests = []
        crawler = SimpleNamespace(config={"headless": False, "tongcheng_wait_for_verification": True},
                                  logger=logging.getLogger("tongcheng-verification-fixture"))

        def serve(route):
            requests.append(route.request.url)
            if route.request.url == search:
                route.fulfill(content_type="text/html", body="""
                  <body>Fixture</body>
                  <script>
                    const list = () => fetch('/miflightapi/ts/list', {method: 'POST'});
                    list().then(response => response.text()).then(() => {
                      setTimeout(list, 1300);
                    });
                  </script>
                """)
            elif route.request.url == LISTING and requests.count(LISTING) == 1:
                route.fulfill(content_type="text/plain", body="/antispider_v2/as/capshow?sign=private-fixture")
            elif route.request.url == LISTING:
                route.fulfill(json=offer)
            else:
                route.abort()

        with tempfile.TemporaryDirectory() as root, sync_playwright() as playwright:
            crawler.user_data_root = root
            engine = playwright.chromium.launch(proxy={"server": "http://127.0.0.1:9"})
            try:
                with engine.new_context() as context:
                    context.route("**/*", serve)
                    with patch.object(BaseCrawler, "browser", return_value=nullcontext(context)), \
                            patch("crawlers.tongcheng_pc.MANUAL_VERIFICATION_SECONDS", 5):
                        rows = fetch_round_trip(crawler, *trip)
            finally:
                engine.close()

        self.assertEqual([quote.price for quote in rows], [2450])
        self.assertEqual(requests, [search, LISTING, LISTING])
        record = crawler.round_trip_diagnostics
        self.assertEqual((record["list_verification_count"], record["list_verification_outcome"]),
                         (1, "list_resumed"))
        self.assertNotIn("private-fixture", json.dumps(record))

    def test_contexts_restore_two_storage_types_and_cookie_scope_before_navigation(self):
        launch = BrowserType.launch
        persistent = BrowserType.launch_persistent_context
        deny_proxy = {"server": "http://127.0.0.1:9"}

        def blocked_launch(engine, **kwargs):
            return launch(engine, proxy=deny_proxy, **kwargs)

        def blocked_persistent(engine, *args, **kwargs):
            return persistent(engine, *args, proxy=deny_proxy, **kwargs)

        def serve(route):
            if route.request.url == SEARCH:
                route.fulfill(body="<title>fixture</title>", content_type="text/html")
            elif route.request.url == LISTING:
                route.fulfill(status=406, body="<p>Fixture rejection</p>", content_type="text/html",
                              headers={"content-length": str(len("<p>Fixture rejection</p>"))})
            else:
                route.abort()

        with sync_playwright() as playwright:
            engine = playwright.chromium.launch(proxy=deny_proxy)
            try:
                with engine.new_context() as context:
                    context.route("**/*", serve)
                    page = context.new_page()
                    page.goto(SEARCH)
                    page.evaluate("""async () => {
                      localStorage.setItem('fixture', 'local');
                      await new Promise((resolve, reject) => {
                        const request = indexedDB.open('fixture', 1);
                        request.onupgradeneeded = () => request.result
                          .createObjectStore('values').put('indexed', 'key');
                        request.onsuccess = () => { request.result.close(); resolve(); };
                        request.onerror = reject;
                      });
                    }""")
                    state = context.storage_state(indexed_db=True)
            finally:
                engine.close()
        state["cookies"] = [
            cookie("cnUser"), cookie("memberIdNew", path="/miflightapi"),
            cookie("cnUser", domain="passport.ly.com"), cookie("cnUser", path="/iflight"),
            cookie("expired", expires=time.time() - 2),
        ]
        with tempfile.TemporaryDirectory() as root, patch.object(BrowserType, "launch", blocked_launch), \
                patch.object(BrowserType, "launch_persistent_context", blocked_persistent):
            for persistent_mode in ("false", "true"):
                with self.subTest(persistent=persistent_mode), patch.dict(
                        os.environ, TONGCHENG_PERSISTENT_PROFILE=persistent_mode):
                    crawler = SimpleNamespace(config={}, user_data_root=root, cloud_storage_state=state,
                                              logger=logging.getLogger("tongcheng-context-fixture"))
                    worker = TongchengDesktop(crawler)
                    worker.expected_search_url = SEARCH
                    with worker.browser() as context:
                        self.assertEqual({c["name"] for c in context.cookies([LISTING])},
                                         {"cnUser", "memberIdNew"})
                        self.assertEqual(len(context.cookies([SEARCH])), 2)
                        self.assertTrue(all(c["expires"] == -1 for c in context.cookies()))
                        context.route("**/*", serve)
                        page = worker.new_page(context)
                        page.goto(SEARCH)
                        self.assertEqual(page.evaluate("localStorage.getItem('fixture')"), "local")
                        self.assertEqual(page.evaluate("""() => new Promise(resolve => {
                          const request = indexedDB.open('fixture', 1);
                          request.onsuccess = () => {
                            const value = request.result.transaction('values').objectStore('values').get('key');
                            value.onsuccess = () => resolve(value.result);
                          };
                        })"""), "indexed")
                        with page.expect_event("requestfinished", predicate=lambda r: r.url == LISTING):
                            page.evaluate("url => fetch(url).then(response => response.status)", LISTING)
                        hit, = worker.diagnostics["list_network_evidence"]
                        self.assertEqual(hit["body_category"], "html_error")
                        self.assertEqual(hit["auth_cookie_names_sent"], ["memberIdNew", "cnUser"])
        self.assertEqual(len(state["cookies"]), 5)
