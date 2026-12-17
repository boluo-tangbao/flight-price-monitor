"""Existing Ctrip desktop access checks shared by PC product queries."""

from contextlib import contextmanager
import re
import time
from urllib.parse import urlsplit

from core.collection import FetchFailure
from core import collection_trace as trace


def check_access(body, url, http_status, stage):
    """Report only fixed marker names, HTTP status and hostname, never page text/tokens."""
    host = urlsplit(str(url)).hostname or "unknown"
    safe_host = trace.safe_location(url)["host"]
    context = f"stage={stage};http={http_status};host={safe_host}"
    trace.note(url=url, http_status=http_status)
    if http_status in (403, 429):
        trace.issue("blocked", "http_rejected")
        raise FetchFailure("blocked", "http_rejected;" + context)
    if re.search(r"whaleguard", body + " " + str(url), re.I):
        trace.issue("blocked", "whaleguard")
        raise FetchFailure("blocked", "verification_page;marker=whaleguard;" + context)
    # A normal SMS-code login form is not evidence of WAF rejection.
    if (host == "passport.ctrip.com" or host.endswith(".passport.ctrip.com")
            or re.search(r"请先登录|请登录后(?:查看|查询)|登录后.{0,6}(?:才|方可).{0,6}(?:查看|查询)", body)):
        trace.issue("login_required", "login_page")
        raise FetchFailure("login_required", "login_page;" + context)
    for marker, pattern in (("security_verification", r"(?:请|需要|须|进行|完成).{0,12}(?:安全验证|访问验证)|^\s*(?:安全验证|访问验证)\s*$"),
                            ("slider", r"滑动验证|拖动.{0,8}滑块|滑块验证"),
                            ("captcha_prompt", r"请.{0,12}(完成|输入).{0,6}验证码")):
        if re.search(pattern, body, re.I | re.M):
            trace.issue("blocked", marker)
            raise FetchFailure("blocked", "verification_marker;marker=" + marker + ";" + context)


def validate_city_pair(fc, tc):
    # PC search is city based. Do not silently widen an airport-only request.
    if fc in {"PVG", "PEK", "PKX", "NRT", "HND", "KIX", "ITM"} or tc in {
            "PVG", "PEK", "PKX", "NRT", "HND", "KIX", "ITM"}:
        raise FetchFailure("unsupported", "airport_scope_not_verified_use_city_code")
    if not re.fullmatch(r"[A-Z]{3}", fc) or not re.fullmatch(r"[A-Z]{3}", tc):
        raise ValueError("Expected uppercase city codes")


RISK_COOKIES = ("cticket", "_bfa", "MKT_CKID")


def prepare_homepage(crawler, ctx, diagnostics):
    """One homepage visit; wait for cookie readiness without refreshing or solving.

    Cookie presence follows upstream's readiness signal, not proof of login or
    server acceptance. Stop on a challenge, including while waiting for cookies.
    """
    page = crawler.new_page(ctx)
    try:
        if diagnostics is not None:
            diagnostics["homepage_visits"] += 1
        response = page.goto("https://flights.ctrip.com/", wait_until="domcontentloaded",
                             timeout=crawler.timeout_ms)
        status = response.status if response else None
        trace.response(response, "https://flights.ctrip.com/")
        check_access("", page.url, status, "homepage")
        check_access(page.inner_text("body", timeout=crawler.timeout_ms), page.url,
                     status, "homepage")
        page.wait_for_timeout(2500)
        deadline = time.monotonic() + min(12, crawler.timeout_ms / 1000)
        while True:
            check_access(page.inner_text("body", timeout=crawler.timeout_ms), page.url,
                         status, "homepage_ready")
            # Scope the check to cookies the browser can send to this entry.
            names = {c.get("name") for c in ctx.cookies(["https://flights.ctrip.com/"])}
            ready = bool(names.intersection(RISK_COOKIES))
            if diagnostics is not None:
                diagnostics["warmup_cookie_present"] = ready
            trace.note(cookie_readiness_observed=ready)
            if ready:
                crawler.logger.info("[ctrip] 首页预热完成；http=%s; risk_cookie_present=true", status)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                trace.issue("error", "warmup_missing_risk_cookie")
                raise FetchFailure("error", "warmup_missing_risk_cookie;stage=homepage_ready;"
                                   f"http={status};host=flights.ctrip.com")
            # Pump browser events so delayed homepage scripts can finish writing.
            page.wait_for_timeout(min(800, max(1, int(remaining * 1000))))
    finally:
        try:
            page.close()
        except Exception:
            pass


@contextmanager
def pc_browser_with_preflight(crawler, diagnostics=None):
    mobile = crawler.use_mobile
    crawler.use_mobile = False
    try:
        trace.step("browser_init")
        with crawler.browser() as context:
            trace.step("warmup")
            prepare_homepage(crawler, context, diagnostics)
            yield context
    finally:
        crawler.use_mobile = mobile
