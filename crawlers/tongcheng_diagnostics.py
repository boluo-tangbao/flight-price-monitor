"""Safe observations of the document and the list requests made by the page."""
import json
import re
from urllib.parse import urljoin, urlsplit

from core import collection_trace as trace
from .tongcheng_upstream.challenge import classify_text


LIST_PATH = "/miflightapi/ts/list"
VERIFICATION_PATH = "/antispider_v2/as/capshow"
VERIFICATION_REQUIRED = "tongcheng_list_verification_required"
AUTH_NAMES = ("memberIdNew", "cnUser")
BUSINESS_CODES = {"0", "200", "401", "403", "429", "444"}
HOSTS = {"www.ly.com", "tiflight.ly.com", "m.ly.com", "ly.com", "login.ly.com", "passport.ly.com"}
TYPES = {"application/json", "text/html", "text/plain", "application/octet-stream",
         "text/javascript", "application/javascript", "application/problem+json"}
NETWORK_ERRORS = {"ERR_ABORTED", "ERR_BLOCKED_BY_CLIENT", "ERR_CONNECTION_RESET",
                  "ERR_CONNECTION_CLOSED", "ERR_NAME_NOT_RESOLVED", "ERR_TIMED_OUT",
                  "ERR_CONNECTION_REFUSED", "ERR_FAILED", "ERR_INTERNET_DISCONNECTED"}
MAX_BODY = 8192


def is_list_verification(value):
    """Match only a first-party verification address and discard its parameters."""
    if not isinstance(value, str) or len(value) > MAX_BODY:
        return False
    target = value.strip().lstrip("\ufeff").strip()
    try:
        parsed = urlsplit(target)
        if parsed.path != VERIFICATION_PATH:
            return False
        if parsed.netloc:
            return (parsed.scheme in ("", "https") and parsed.hostname in HOSTS
                    and parsed.username is None and parsed.password is None
                    and parsed.port in (None, 443))
        return not parsed.scheme and target.startswith("/") and not target.startswith("//")
    except ValueError:
        return False


def verification_location(value, base):
    if is_list_verification(value):
        return trace.safe_location(urljoin(base, value.strip().lstrip("\ufeff").strip()))
    return None


def list_endpoint(url):
    target = urlsplit(url)
    return target.path.rstrip("/").endswith(LIST_PATH)


def _site_host(url):
    host = urlsplit(url).hostname or ""
    if host in HOSTS:
        return host
    return "other_site_subdomain" if host.endswith(".ly.com") else "other"


def _request_fields(request):
    method, resource = getattr(request, "method", None), request.resource_type
    return {"method": method if method in ("GET", "POST", "HEAD", "OPTIONS") else "other",
            "resource_type": resource if resource in ("document", "xhr", "fetch", "script") else "other"}


def _headers(response):
    headers = getattr(response, "headers", {})
    mime = headers.get("content-type", "").partition(";")[0].strip().lower()
    safe = {"content_type": mime if mime in TYPES else "other_or_missing"}
    for name in ("content-length", "retry-after"):
        value = headers.get(name, "")
        if re.fullmatch(r"[0-9]{1,9}", value):
            safe[name.replace("-", "_")] = int(value)
    return safe


def _auth_on_wire(request):
    try:
        header = request.header_value("cookie")
        names = {item.strip().partition("=")[0] for item in (header or "").split(";") if "=" in item}
        return [name for name in AUTH_NAMES if name in names]
    except Exception:
        return None


def classify_406(response, safe_headers, request=None):
    """Read only a completed response with an explicitly small, unencoded body."""
    declared = safe_headers.get("content_length")
    mime = safe_headers["content_type"]
    if response.headers.get("content-encoding", "").lower() not in ("", "identity"):
        return {"body_category": "body_not_inspected", "body_inspection_limit": "encoded_body"}
    if declared is None and request is not None:
        try:
            measured = request.sizes()["responseBodySize"]
            if type(measured) is int and measured > 0:
                declared = measured
        except Exception:
            pass
    if declared is None or declared > MAX_BODY:
        return {"body_category": "body_not_inspected",
                "body_inspection_limit": "size_unknown" if declared is None else "size_limit"}
    try:
        raw = response.body()
    except Exception:
        return {"body_category": "body_unavailable"}
    if len(raw) > MAX_BODY:
        return {"body_category": "body_not_inspected", "body_inspection_limit": "size_limit"}
    if not raw.strip():
        return {"body_category": "empty"}
    body = raw.decode("utf-8", "replace").lstrip("\ufeff").strip()
    if body.startswith("<") or mime == "text/html":
        # Classify visible-looking markers without retaining markup or attributes.
        visible = re.sub(r"<!--.*?-->|<(?:script|style)\b[^>]*>.*?</(?:script|style)>",
                         "", body, flags=re.I | re.S)
        signal = classify_text(re.sub(r"<[^>]*>", " ", visible))
        return {"body_category": {"blocked": "verification_html", "login": "login_html"}.get(
            signal.status if signal else None, "html_error")}
    if body.startswith(("{", "[")) or mime in ("application/json", "application/problem+json"):
        try:
            data = json.loads(body)
        except ValueError:
            return {"body_category": "invalid_json"}
        code = data.get("code") if isinstance(data, dict) else None
        safe = {"body_category": "unexpected_json"}
        if str(code) in BUSINESS_CODES:
            safe["business_code"] = int(code)
            if str(code) in {"401", "403", "429", "444"}:
                safe["body_category"] = "business_rejection_json"
        return safe
    return {"body_category": "unrecognized_body"}


def observe_document(diagnostics, response, page, expected, summarize):
    try:
        request = response.request
        if request.resource_type != "document" or request.frame != page.main_frame:
            return
        trail = diagnostics.setdefault("document_trail", [])
        if len(trail) < 12:
            trail.append(dict(summarize(response.url, expected), http=response.status,
                              followed_redirect=getattr(request, "redirected_from", None) is not None,
                              **_request_fields(request), **_headers(response)))
    except Exception:
        pass


def install_list_evidence(page, diagnostics):
    def finished(request):
        try:
            url = request.url
            if _site_host(url) == "other" or not list_endpoint(url):
                return
            records = diagnostics.setdefault("list_network_evidence", [])
            if len(records) >= 12:
                return
            response = request.response()
            if response is None:
                return
            item = {"host": _site_host(url), "path": LIST_PATH, "http": response.status,
                    **_request_fields(request), **_headers(response),
                    "auth_cookie_names_sent": _auth_on_wire(request)}
            if response.status == 406:
                item.update(classify_406(response, item, request))
            records.append(item)
            fields = {key: value for key, value in item.items() if key not in ("path", "host", "http")}
            trace.event("list_request_completed", "http_error" if response.status >= 400 else "ok",
                        "tongcheng_list_http_406" if response.status == 406 else None,
                        url=url, http_status=response.status, **fields)
        except Exception:
            pass

    def failed(request):
        try:
            if _site_host(request.url) == "other":
                return
            rows = diagnostics.setdefault("network_error_categories", [])
            if len(rows) < 12:
                value = (request.failure or "").removeprefix("net::")
                rows.append({"category": value if value in NETWORK_ERRORS else "other_network_error",
                             "host": _site_host(request.url), **_request_fields(request)})
        except Exception:
            pass

    def page_error(error):
        try:
            rows = diagnostics.setdefault("script_error_categories", [])
            if len(rows) < 12:
                name = getattr(error, "name", None)
                if not name:
                    name = str(error).partition(":")[0]
                rows.append(name if name in ("Error", "TypeError", "ReferenceError", "SyntaxError",
                                              "RangeError", "SecurityError") else "other_script_error")
        except Exception:
            pass

    page.on("requestfinished", trace.bind_callback(finished))
    page.on("requestfailed", failed)
    page.on("pageerror", page_error)
