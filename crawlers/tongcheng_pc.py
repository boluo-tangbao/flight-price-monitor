"""Isolated adapter for the pinned upstream Tongcheng desktop workflow."""
import os
from pathlib import Path
from urllib.parse import urlsplit
from contextlib import contextmanager
import re
import time
from weakref import WeakKeyDictionary

from playwright.sync_api import Error as BrowserError, Request

from core import collection_trace as trace
from core.collection import FetchFailure

from .tongcheng_diagnostics import (AUTH_NAMES, HOSTS, VERIFICATION_PATH, VERIFICATION_REQUIRED,
                                    install_list_evidence, is_list_verification, list_endpoint,
                                    observe_document)
from .tongcheng_upstream.browser import BaseCrawler, _dedupe_cookies
from .tongcheng_upstream.roundtrip import InternationalRoundTrip
from .tongcheng_upstream.challenge import (ChallengeContext, ChallengeHandler, ChallengeOutcome,
                                           blocked_signal, classify_text, dispatch_browser_challenge)


MANUAL_VERIFICATION_SECONDS = 90
PREVIEW_OBSERVATION_SECONDS = 8


class ManualVerification(ChallengeHandler):
    """Keep the search context alive while the site handles manual verification."""

    def on_navigation(self, page, ctx):
        worker = ctx.crawler
        ready = getattr(worker, "_verification_ready", None)
        details = worker._detail_document is not None
        deadline = worker._verification_deadline
        last_hint = None
        while time.monotonic() < deadline:
            try:
                if page.is_closed():
                    return ChallengeOutcome(detail="browser_closed")
                active, login = worker._verification_surfaces(page, deadline)
                target = active[0] if active else "no_surface"
                if target != last_hint:
                    worker._prompt_verification(target)
                    last_hint = target
                if login:
                    return ChallengeOutcome(detail="login_required")
                matching = worker.matches_search(page.url)
                if not matching and not is_list_verification(page.url) and target != "main_page":
                    return ChallengeOutcome(detail="search_context_lost")
                if matching and not active and not worker._surface_read_incomplete:
                    if details:
                        if worker._detail_document != worker._main_navigations or ready is None:
                            return ChallengeOutcome(detail="detail_context_lost")
                        if ready() and time.monotonic() < deadline and worker.matches_search(page.url):
                            return ChallengeOutcome(handled=True, detail="detail_resumed")
                    elif worker.list_response_resumed:
                        return ChallengeOutcome(handled=True, detail="list_resumed")
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    page.wait_for_timeout(max(1, min(350, int(remaining * 1000))))
            except KeyboardInterrupt:
                return ChallengeOutcome(detail="cancelled")
            except BrowserError:
                if page.is_closed():
                    return ChallengeOutcome(detail="browser_closed")
                return ChallengeOutcome(detail="surface_unavailable")
        return ChallengeOutcome(detail="timed_out")


class TongchengDesktop(InternationalRoundTrip, BaseCrawler):
    name = "tongcheng"
    profile_name = "tongcheng-pc"
    use_mobile = False
    AUTH_COOKIES = AUTH_NAMES

    def __init__(self, crawler, diagnostics=None):
        config = dict(crawler.config)
        self.cloud_storage_state = getattr(crawler, "cloud_storage_state", None)
        self.native_context_probe = getattr(crawler, "tongcheng_native_context_probe", False)
        self.context_probe = getattr(crawler, "tongcheng_context_probe", None)
        self.manual_verification = (config.get("tongcheng_wait_for_verification") is True
                                    and config.get("headless") is False
                                    and self.cloud_storage_state is None)
        self.stop_on_access = True
        config["slider"] = {"auto": False}
        verification_seconds = config.get("tongcheng_verification_timeout_seconds", MANUAL_VERIFICATION_SECONDS)
        if type(verification_seconds) is not int or not 1 <= verification_seconds <= 900:
            raise ValueError("Tongcheng verification timeout must be 1–900 seconds")
        self.verification_seconds = verification_seconds
        self.pending_list_verification = False
        self._verification_pending = False
        self.verification_recovered = False
        self.list_response_resumed = False
        self._verification_generation = 0
        self._search_requests = WeakKeyDictionary()
        self._main_navigations = 0
        self._detail_document = None
        self.verification_stage = "search_navigation"
        self._verification_deadline = 0
        self._surface_read_incomplete = False
        self._verification_pages = []
        self._observed_surfaces = set()
        self.cloud_persistent_profile = (
            self.cloud_storage_state is not None and (
                getattr(crawler, "tongcheng_context_mode", None) == "persistent"
                if self.native_context_probe else os.environ.get("TONGCHENG_PERSISTENT_PROFILE") == "true")
        )
        config["user_data_dir"] = str(Path(crawler.user_data_root).resolve())
        channel = config.get("tongcheng_pc_browser_channel")
        if self.native_context_probe:
            config.update(slider={"auto": False}, stealth=False, browser_channel=channel or "chromium")
        elif self.cloud_storage_state is not None:
            headed = os.environ.get("TONGCHENG_PREVIEW_HEADED") == "true"
            config.update(slider={"auto": False}, stealth=False, headless=not headed, browser_channel="chromium")
        elif channel:
            config["browser_channel"] = channel
        super().__init__(config, crawler.logger)
        self.diagnostics = diagnostics if diagnostics is not None else {}
        self.last_outcome = None
        self.probe_mode = self.cloud_storage_state is None and not self.native_context_probe

    def _restore_cloud_profile(self, ctx):
        try:
            ctx.set_storage_state(self._transport_state())
        except Exception:
            raise FetchFailure("error", "tongcheng_cloud_profile_restore_failed") from None

    def _transport_state(self):
        state = self.cloud_storage_state
        cookies = _dedupe_cookies(self._restore_plan([], state["cookies"]))
        return state if len(cookies) == len(state["cookies"]) else dict(state, cookies=cookies)

    def _browser_evidence(self, ctx, expected):
        mode = ("upstream_persistent_chromium" if self.cloud_persistent_profile else
                "upstream_lifecycle_chromium" if self.cloud_storage_state is not None else
                "project_persistent_profile")
        self.diagnostics["browser_mode"] = mode
        try:
            fp = self.fingerprint()
            native = self.native_context_probe or self.cloud_storage_state is not None
            channel = self.config.get("browser_channel") or "chromium"
            version = ctx.browser.version
            safe = {"channel": channel if channel in ("chromium", "chrome", "msedge") else "other",
                    "version": version if isinstance(version, str) and re.fullmatch(r"[\d.]{1,25}", version) else None,
                    "headless": False if self.probe_mode else self.headless,
                    "viewport": fp["viewport"],
                    "locale": fp["locale"] if re.fullmatch(r"[a-zA-Z-]{1,24}", fp["locale"]) else "other",
                    "timezone": fp["timezone"],
                    "ua_mode": "native" if native else "configured",
                    "init_script": False if native else bool(fp["stealth"])}
            self.diagnostics["browser_config"] = safe
        except Exception:
            pass
        try:
            names = {item["name"] for item in ctx.cookies([expected]) if item.get("value")}
            self.diagnostics["auth_cookie_in_search_context"] = bool(names.intersection(self.AUTH_COOKIES))
        except Exception:
            self.diagnostics["auth_cookie_in_search_context"] = None

    def new_page(self, ctx):
        page = super().new_page(ctx)
        def count_search(request):
            target = urlsplit(request.url)
            if (request.resource_type == "document" and target.hostname == "www.ly.com"
                    and target.path == "/iflight/book1.html"):
                self.diagnostics["search_document_requests"] = self.diagnostics.get("search_document_requests", 0) + 1
            if (isinstance(request, Request) and list_endpoint(request.url)
                    and self.matches_search(page.url)):
                try:
                    if request.frame == page.main_frame:
                        self._search_requests[request] = self._verification_generation
                except BrowserError:
                    pass
        page.on("request", count_search)
        if getattr(self, "expected_search_url", None):
            try:
                install_list_evidence(page, self.diagnostics)
            except Exception:
                pass
        return page

    @contextmanager
    def browser(self, *args, **kwargs):
        with super().browser(*args, **kwargs) as ctx:
            expected = getattr(self, "expected_search_url", None)
            if expected:
                self._browser_evidence(ctx, expected)
                ctx.on("page", self._watch_verification_page)
                ctx.on("requestfailed", self._verification_request_failed)
                ctx.on("response", self._verification_response)
            if self.context_probe:
                self.context_probe(ctx, expected)
            try:
                yield ctx
                reader = getattr(self, 'detail_reader', None)
                if reader is not None and self.last_outcome in ('ok', 'error') and self._last_page is not None:
                    self._detail_document = self._main_navigations
                    self.detail_quotes = reader(self._last_page)
                    try:
                        self.check_verification(self._last_page)
                    except FetchFailure as failure:
                        failure.prices = self.detail_quotes
                        raise
            finally:
                if expected and self._last_page is not None:
                    try:
                        from .tongcheng_roundtrip import navigation_summary
                        self.diagnostics["final_destination"] = navigation_summary(self._last_page.url, expected)
                    except Exception:
                        pass

    def _watch_retry_after(self, page):
        # The pilot records only safe response counts/statuses via capture.
        # Upstream's scene dumps and scheduler backoff are outside this adapter.
        def page_status(response):
            try:
                target = urlsplit(response.url)
                if target.hostname == "www.ly.com" and target.path == "/iflight/book1.html":
                    resource = getattr(getattr(response, "request", None), "resource_type", None)
                    if resource in (None, "document"):
                        self.diagnostics["page_http_status"] = response.status
                if expected := getattr(self, "expected_search_url", None):
                    from .tongcheng_roundtrip import navigation_summary
                    observe_document(self.diagnostics, response, page, expected, navigation_summary)
            except Exception:
                pass
        page.on("response", page_status)
        if expected := getattr(self, "expected_search_url", None):
            from .tongcheng_roundtrip import navigation_summary

            def navigated(frame):
                try:
                    if frame != page.main_frame:
                        return
                    snapshot = navigation_summary(frame.url, expected)
                    trail = self.diagnostics.setdefault("navigation_trail", [])
                    if len(trail) < 12 and (not trail or snapshot != trail[-1]):
                        trail.append(snapshot)
                        trace.event("navigation_observed", url=frame.url,
                                    search_parameter=snapshot["search_parameter"])
                except Exception:
                    pass

            page.on("framenavigated", trace.bind_callback(navigated))

    def check_search_access(self, page):
        from .tongcheng_roundtrip import check_access
        check_access(page.url, "", self.diagnostics.get("page_http_status"), check_host=False)

    def matches_search(self, url):
        from .tongcheng_roundtrip import navigation_summary
        expected = getattr(self, "expected_search_url", None)
        if not expected:
            return False
        location = navigation_summary(url, expected)
        return location["same_search_location"] and location["search_parameter"] == "matching"

    def note_list_verification(self, location):
        self.pending_list_verification = True
        count = self.diagnostics.get("list_verification_count", 0)
        self.diagnostics["list_verification_count"] = count + 1
        self._observe_verification("list_response", location, "verification_address", new=True)
        trace.event("list_verification_detected", "blocked", VERIFICATION_REQUIRED,
                    url="https://" + location["host"] + location["path"], http_status=200)

    def note_list_progress(self, response):
        page = self._last_page
        if not self._verification_pending or not self.matches_search(page.url):
            return
        request = getattr(response, "request", None)
        if isinstance(request, Request) and self._search_requests.get(request) != self._verification_generation:
            return
        self.list_response_resumed = True

    def list_response_matches_search(self, response):
        request = getattr(response, "request", None)
        return (not isinstance(request, Request) or request in self._search_requests)

    def _stage(self):
        if self.pending_list_verification and self._detail_document is None:
            return "list_response"
        return self.diagnostics.get("detail_stage", self.verification_stage)

    def _observe_verification(self, surface, location, category, *, new=False):
        if not self._verification_pending or new:
            self._verification_generation += 1
            self.list_response_resumed = False
        self._verification_pending = True
        trail = self.diagnostics.setdefault("verification_observations", [])
        stage = "list_response" if surface == "list_response" else self._stage()
        entry = dict(location, surface=surface, stage=stage, category=category)
        if len(trail) < 16 and (not trail or trail[-1] != entry):
            trail.append(entry)

    def _watch_verification_page(self, page):
        self._verification_pages.append(page)

        def navigated(frame):
            main = frame == page.main_frame
            primary = page == self._last_page
            if main and primary:
                self._main_navigations += 1
            if is_list_verification(frame.url):
                surface = ("main_page" if primary else "popup") if main else "iframe"
                self._observe_verification(surface, trace.safe_location(frame.url), "navigation", new=True)

        page.on("framenavigated", navigated)

    def _verification_request_failed(self, request):
        if request.resource_type == "document" and is_list_verification(request.url):
            self._observe_verification("document", trace.safe_location(request.url), "load_failed")

    def _verification_response(self, response):
        if (response.status >= 400 and response.request.resource_type == "document"
                and is_list_verification(response.url)):
            self._observe_verification("document", trace.safe_location(response.url), "http_load_failed")

    def _observe_list_prompt(self, page):
        started = time.monotonic()
        deadline = started + PREVIEW_OBSERVATION_SECONDS
        window = {"result": "elapsed", "limit_seconds": PREVIEW_OBSERVATION_SECONDS}
        self.diagnostics["verification_window"] = window
        try:
            while time.monotonic() < deadline:
                if page.is_closed():
                    window["result"] = "page_closed"
                    break
                self._verification_surfaces(page, deadline)
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    page.wait_for_timeout(min(250, max(1, int(remaining * 1000))))
        except BrowserError:
            window["result"] = "observation_interrupted"
        finally:
            window["elapsed_ms"] = round((time.monotonic() - started) * 1000)

    def _verification_surfaces(self, page, deadline=None):
        targets = [page]
        targets.extend(other for other in self._verification_pages if other != page and not other.is_closed())
        active, seen = [], set()
        login = False
        self._surface_read_incomplete = False
        for target in targets:
            for frame in getattr(target, "frames", None) or [target]:
                url = frame.url
                parsed = urlsplit(url)
                if parsed.hostname not in HOSTS:
                    continue
                surface = ("main_page" if target == page else "popup") if frame == getattr(target, "main_frame", target) else "iframe"
                capshow = is_list_verification(url)
                try:
                    remaining = deadline - time.monotonic() if deadline is not None else 0.15
                    if remaining <= 0:
                        self._surface_read_incomplete = True
                        return active, login
                    body = frame.inner_text("body:visible", timeout=max(1, min(150, int(remaining * 1000))))[:2500]
                except BrowserError:
                    self._surface_read_incomplete = True
                    body = ""
                location = trace.safe_location(url)
                signal = classify_text(body, (parsed.hostname or "") + parsed.path)
                window = self.diagnostics.get("verification_window")
                if window is not None:
                    prompt = classify_text(body, ignore_url=True)
                    if prompt and prompt.status == "blocked":
                        window.setdefault("prompt_text_observed_on", surface)
                    if capshow:
                        try:
                            if frame.evaluate("document.readyState") == "complete":
                                window.setdefault("document_ready_on", surface)
                            controls = frame.locator("button:visible, input:visible, [role=button]:visible")
                            if controls.count():
                                window.setdefault("control_observed_on", surface)
                        except BrowserError:
                            self._surface_read_incomplete = True
                if capshow or (signal and signal.status == "blocked"):
                    category = signal.kind if signal and signal.status == "blocked" else "verification_address"
                    key = (frame, surface, location["host"], location["path"], category)
                    seen.add(key)
                    if key not in self._observed_surfaces:
                        self._observe_verification(surface, location, category, new=not capshow)
                    if surface not in active:
                        active.append(surface)
                elif surface == "main_page" and signal and signal.status == "login":
                    login = True
        self._observed_surfaces = seen
        return active, login

    def _prompt_verification(self, target):
        instruction = {
            "main_page": "请在原同程搜索标签页按站点提示操作。",
            "popup": "请在同程浏览器新开的标签页或弹窗按站点提示操作。",
            "iframe": "请在同程浏览器窗口内嵌的验证区域按站点提示操作。",
            "no_surface": "原同程窗口当前无可见验证界面，保留窗口等页面自行显示或恢复。",
        }[target]
        self.logger.warning(
            "[tongcheng] %s 需要人工验证。%s"
            "本次接管总时限 %d 秒，终端 Ctrl+C 可取消。",
            self._stage(), instruction, self.verification_seconds,
            extra={"tongcheng_manual_verification_prompt": True})

    def check_verification(self, page, *, ready=None):
        if page.is_closed() and not self._verification_pending:
            return None
        _, login = self._verification_surfaces(page)
        if not self._verification_pending:
            if login:
                raise FetchFailure("login_required", "tongcheng_login_page")
            return None
        is_list = self.pending_list_verification
        trace.step("list_verification" if is_list else "verification")
        outcome = ChallengeOutcome(detail="stopped")
        if (is_list and self.cloud_storage_state is not None
                and os.environ.get("TONGCHENG_PREVIEW_OBSERVE") == "true"
                and "verification_window" not in self.diagnostics):
            self._observe_list_prompt(page)
        if self.manual_verification:
            context = ChallengeContext(plat=self.name, surface="pc", page=page,
                                       crawler=self, signal=blocked_signal(marker=VERIFICATION_PATH))
            self._verification_ready = ready
            if not self._verification_deadline:
                self._verification_deadline = time.monotonic() + self.verification_seconds
            try:
                outcome = dispatch_browser_challenge(page, context, handler=ManualVerification())
            finally:
                self._verification_ready = None
        self.diagnostics["verification_outcome"] = outcome.detail
        if is_list:
            self.diagnostics["list_verification_outcome"] = outcome.detail
        if outcome.handled:
            self._verification_pending = self.pending_list_verification = False
            self.verification_recovered = True
            return outcome
        if outcome.detail == "login_required":
            trace.issue("login_required", "tongcheng_login_page")
            raise FetchFailure("login_required", "tongcheng_login_page")
        reason = VERIFICATION_REQUIRED if is_list else "tongcheng_verification_page"
        trace.issue("blocked", reason)
        raise FetchFailure("blocked", reason)

    def path_gate(self, path, dim="", **kwargs):
        # Explicit isolated acceptance only; no production policy/scheduler state.
        return True

    def path_note(self, path, status, **kwargs):
        self.last_outcome = status
        self.diagnostics["list_outcome"] = status

    def _sleep(self):
        # The pilot has exactly one date; there is no next query to pace.
        pass

    @staticmethod
    def _exc_status(exc):
        from json import JSONDecodeError
        if isinstance(exc, (JSONDecodeError, UnicodeDecodeError)):
            return "parse_error"
        name = type(exc).__name__.lower()
        if "json" in name or "decode" in name:
            return "parse_error"
        if isinstance(exc, TimeoutError) or "timeout" in name:
            return "timeout"
        return "error"
