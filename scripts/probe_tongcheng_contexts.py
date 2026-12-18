"""Compare one Tongcheng search at a time using the project's dedicated profile."""
import argparse
from datetime import date, datetime
import json
import logging
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.cloud_session import minimal_state
from core.collection import FetchFailure, collect, result_summary
from crawlers.tongcheng import TongchengCrawler
from crawlers.tongcheng_diagnostics import AUTH_NAMES
from crawlers.tongcheng_roundtrip import cloud_report_diagnostics
from main import build_routes, load_config


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.roundtrip.example.yaml")
    ap.add_argument("--browser-channel", choices=("msedge", "chrome", "chromium"))
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--wait-for-verification", action="store_true",
                    help="In group A, allow up to 90 seconds for manual verification")
    ap.add_argument("--evidence-dir", type=Path, help="Write sanitized per-group observations")
    args = ap.parse_args()
    if args.wait_for_verification and not args.headed:
        ap.error("--wait-for-verification requires --headed")
    config = load_config(args.config)
    route, = [route for route in build_routes(config) if not route.segments]
    depart, = route.dates
    back, = route.return_dates
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if date.fromisoformat(depart) < today:
        ap.error("Configured departure is in the past; select an explicit current itinerary first")
    settings = dict(config.get("crawler") or {})
    settings.update((config.get("comparison") or {}).get("crawler") or {})
    source = Path(settings.get("user_data_dir", "user_data")).resolve() / "tongcheng-pc"
    if not (source / "Default").is_dir():
        ap.error("The project's dedicated Tongcheng login profile is missing")
    channel = args.browser_channel or settings.get("tongcheng_pc_browser_channel") or "msedge"
    trip = (route.from_code, route.to_code, depart, back)
    with TemporaryDirectory(prefix="tongcheng-context-comparison-") as directory:
        try:
            shutil.copytree(source, Path(directory) / "tongcheng-pc",
                            ignore=shutil.ignore_patterns("Singleton*", "lockfile"))
        except OSError:
            ap.error("Could not copy the dedicated profile. Close its browser before retrying")
        settings.update(user_data_dir=directory, headless=not args.headed,
                        tongcheng_pc_browser_channel=channel,
                        tongcheng_wait_for_verification=args.wait_for_verification,
                        tongcheng_round_trip_fare_details=False)
        state = None

        def before_search(ctx, search_url):
            if not any(c["name"] in AUTH_NAMES and c.get("value") for c in ctx.cookies([search_url])):
                raise FetchFailure("login_required", "tongcheng_probe_no_scoped_auth_cookie_no_request")

        def capture_state(ctx, search_url):
            nonlocal state
            before_search(ctx, search_url)
            state = minimal_state(ctx.storage_state(indexed_db=True), platform="tongcheng")

        logger = logging.getLogger("tongcheng_context_probe")
        logger.propagate = False
        logger.addHandler(logging.NullHandler())
        if args.wait_for_verification:
            prompt = logging.StreamHandler()
            prompt.addFilter(lambda record: getattr(record, "tongcheng_manual_verification_prompt", False))
            logger.addHandler(prompt)
        for group, mode in (("A", "full_profile"), ("B", "ephemeral"), ("C", "persistent")):
            if group != "A":
                print(f"Type {group} to run its single search, or press Enter to stop.", flush=True)
                if sys.stdin.readline().strip() != group:
                    break
            crawler = TongchengCrawler(settings, logger)
            crawler.tongcheng_native_context_probe = True
            crawler.tongcheng_context_mode = mode
            crawler.tongcheng_context_probe = capture_state if group == "A" else before_search
            if group != "A":
                crawler.cloud_storage_state = state
            result = collect(crawler, *trip)
            report = {"group": group, "mode": mode, "query": trip,
                      "status": result.status, "evidence": result.evidence,
                      **result_summary(result, "tongcheng", *trip),
                      "trace": result.diagnostics,
                      "diagnostics": cloud_report_diagnostics(getattr(crawler, "round_trip_diagnostics", {}))}
            if args.evidence_dir:
                args.evidence_dir.mkdir(parents=True, exist_ok=True)
                (args.evidence_dir / (group + ".json")).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False), flush=True)
            if state is None or result.status in ("login_required", "blocked"):
                break


if __name__ == "__main__":
    main()
