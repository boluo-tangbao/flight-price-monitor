"""机票价格监控 主入口

用法:
    python main.py                # 按 config.yaml 配置启动定时监控
    python main.py --once         # 立即跑一次后退出
    python main.py -c other.yaml  # 指定配置文件
"""
import argparse
import json
import sys
import os
from pathlib import Path
from datetime import date as Date, datetime, timezone
from time import monotonic
from uuid import uuid4

import yaml

from core.logger import setup_logger
from core.models import Route
from core.multi_city import build_multi_city_route, monitor_multi_city
from core.storage import PriceStorage
from core.alerter import Alerter
from core.scheduler import run_scheduler
from core.notifier import build_notifier
from crawlers import REGISTRY
from core.collection import collect, FetchFailure, session_failure
from core.collection_trace import RUN_ID
from core.cloud_session import decode_state, detach_cloud_states
from core.health import HealthMonitor
from core.itinerary_summary import run_itinerary_summary
from core.round_trip_comparison import (cloud_comparison_report, compare_round_trips,
                                       comparison_settings, validate_comparison_route)


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_routes(cfg: dict):
    routes = []
    for r in cfg.get("routes", []):
        trip_type = r.get("trip_type", "one_way")
        if trip_type == "multi_city":
            routes.append(build_multi_city_route(r))
            continue
        if "segments" in r:
            raise ValueError("segments requires trip_type: multi_city")
        returns = list(r.get("return_dates", []))
        if trip_type not in ("one_way", "round_trip"):
            raise ValueError("trip_type must be one_way, round_trip or multi_city")
        if bool(returns) != (trip_type == "round_trip"):
            raise ValueError("round_trip requires return_dates; one_way must omit return_dates")
        dates = list(r.get("dates", []))
        for d in dates + returns:
            Date.fromisoformat(str(d))
        if returns and (not dates or any(str(ret) <= str(dep) for dep in dates for ret in returns)):
            raise ValueError("Every return date must be after every departure date")
        routes.append(Route(
            from_code=r["from"],
            from_name=r.get("from_name", r["from"]),
            to_code=r["to"],
            to_name=r.get("to_name", r["to"]),
            dates=[str(d) for d in dates],
            alert_threshold=float(r.get("alert_threshold", 0) or 0),
            trip_type=trip_type,
            return_dates=[str(d) for d in returns],
            checked_baggage_required=bool(r.get("checked_baggage_required", False)),
        ))
    return routes


def make_job(cfg: dict, logger, storage: PriceStorage, alerter: Alerter, *,
             comparison=False, cloud=False, cloud_platform=None):
    crawler_cfg = cfg.get("crawler", {})
    platforms = cfg.get("platforms", ["ctrip", "fliggy", "tongcheng"])
    configured_routes = build_routes(cfg)
    summary_mode = (cfg.get("notifier") or {}).get("round_summary") is True
    routes = [route for route in configured_routes if not route.segments]
    multi_city_routes = [route for route in configured_routes if route.segments]
    if summary_mode:
        if any(route.trip_type != "one_way" or route.checked_baggage_required for route in routes):
            raise ValueError("The combined report supports multi-city and one-way ticket-price monitoring")
        if cloud_platform:
            platforms = [cloud_platform]
        crawler_cfg = dict(crawler_cfg, ctrip_pc_one_way_details=True)
    elif comparison:
        validate_comparison_route(routes)
        platforms, crawler_cfg = comparison_settings(cfg, REGISTRY, [cloud_platform] if cloud_platform else None)
    elif cloud and cloud_platform:
        platforms = [cloud_platform]
    cloud_state = detach_cloud_states() if cloud else {}
    cloud_errors = {}
    session_events = {}
    if cloud:
        crawler_cfg.update(headless=True, pc_browser_channel="chromium",
                           tongcheng_pc_browser_channel="chromium", fliggy_pc_browser_channel="chromium")
    health = HealthMonitor(storage, None if comparison or summary_mode else alerter.notifier,
                           cfg.get("health"))

    crawlers = []
    for name in platforms:
        cls = REGISTRY.get(name)
        if cls is None:
            logger.warning("未知平台: %s，已跳过", name)
            continue
        crawler = cls(crawler_cfg, logger)
        if cloud:
            started = monotonic()
            started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            encoded = cloud_state.pop(name, "")
            if not encoded:
                cloud_errors[name] = "cloud_session_missing_no_request"
            else:
                try:
                    crawler.cloud_storage_state = decode_state(encoded, platform=name)
                except FetchFailure:
                    cloud_errors[name] = "cloud_session_invalid_or_expired_no_request"
            session_events[name] = {
                "stage": "session_load", "started_at": started_at,
                "ended_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "elapsed_ms": int((monotonic() - started) * 1000),
                "result": "login_required" if name in cloud_errors else "ok",
            }
            if name in cloud_errors:
                session_events[name]["reason"] = cloud_errors[name]
        crawlers.append(crawler)

    ctrip = next((crawler for crawler in crawlers if crawler.name == "ctrip"), None)

    def job():
        requested_run = os.environ.get("FLIGHT_MONITOR_RUN_ID", "")
        run_id = requested_run if RUN_ID.fullmatch(requested_run) else uuid4().hex
        logger.info("===== 开始一轮抓取 =====")
        if summary_mode:
            run_itinerary_summary(configured_routes, crawlers, cloud_errors, session_events, health,
                                  alerter, logger, storage, run_id,
                                  export_dir=os.environ.get("FLIGHT_MONITOR_EXPORT_DIR") or
                                  (Path(storage.db_path).parent if cloud else None))
            logger.info("===== 本轮抓取结束 =====")
            return
        for route in routes:
            all_prices = []
            round_results = {}
            for c in crawlers:
                for date in route.dates:
                    for ret in (route.return_dates or [""]):
                        if c.name in cloud_errors:
                            result = session_failure(c.name, route.from_code, route.to_code, str(date), ret,
                                                     cloud_errors[c.name], run_id, session_events[c.name])
                            elapsed_ms = 0
                        else:
                            result = collect(c, route.from_code, route.to_code, str(date), ret,
                                             run_id=run_id, session_event=session_events.get(c.name))
                            elapsed_ms = c.last_elapsed_ms
                        collection_id = health.record(c.name, route, str(date), ret, result, elapsed_ms,
                                                      run_id=run_id)
                        logger.info("[采集状态] %s %s->%s %s 返=%s %s (%dms)",
                                    c.name, route.from_code, route.to_code, date, ret,
                                    result.status, elapsed_ms)
                        if ret:
                            for quote in result.prices:
                                health.save_round_trip(quote, collection_id)
                            if comparison:
                                round_results[c.name] = result
                            elif route.checked_baggage_required and crawler_cfg.get("round_trip_fare_details") is True:
                                alerter.report_round_trip_options(route, str(date), ret, result)
                            else:
                                for quote in result.prices:
                                    alerter.check_round_trip(route, quote)
                        else:
                            storage.save_many(result.prices)
                            all_prices.extend(result.prices)
            if comparison:
                report = compare_round_trips(route, route.dates[0], route.return_dates[0], round_results)
                if cloud:
                    exported = cloud_comparison_report(report, run_id)
                    for name, outcome in exported["platforms"].items():
                        outcome["diagnostics"] = {"run_id": run_id, "trace_id": outcome["trace_id"],
                                                  "file": "collection-evidence.json"}
                    if "tongcheng" in report["platforms"]:
                        from crawlers.tongcheng_roundtrip import cloud_report_diagnostics
                        tongcheng = next(c for c in crawlers if c.name == "tongcheng")
                        exported["platforms"]["tongcheng"]["diagnostics"].update(
                            cloud_report_diagnostics(getattr(tongcheng, "round_trip_diagnostics", {})))
                    directory = Path(os.environ.get("FLIGHT_MONITOR_EXPORT_DIR") or
                                     Path(storage.db_path).parent)
                    out = directory / "comparison.json"
                    out.write_text(json.dumps(exported, ensure_ascii=False, indent=2), encoding="utf-8")
                alerter.report_joint_round_trip(route, report)
            else:
                alerter.check_and_alert(route, all_prices)
        if ctrip is not None:
            for route in multi_city_routes:
                monitor_multi_city(route, ctrip, health, alerter, logger, run_id,
                                   session_error=cloud_errors.get("ctrip"),
                                   session_event=session_events.get("ctrip"))
        elif multi_city_routes:
            logger.info("[多程采集] 本轮未启用携程，跳过 %d 条行程", len(multi_city_routes))
        health.notify()
        logger.info("===== 本轮抓取结束 =====")

    return job


def main():
    ap = argparse.ArgumentParser(description="机票价格监控工具")
    ap.add_argument("-c", "--config", default="config.yaml", help="配置文件路径")
    ap.add_argument("--once", action="store_true", help="只运行一次后退出")
    ap.add_argument("--compare", action="store_true", help="按 comparison 配置做多平台联合监控")
    ap.add_argument("--cloud", action="store_true", help="从 Actions Secrets 加载三平台会话并导出联合结果")
    ap.add_argument("--cloud-platform", choices=["ctrip", "fliggy", "tongcheng"], help="只诊断该云端平台，不发微信")
    ap.add_argument("--preview-db", type=Path, help="Isolated database for a single-platform cloud preview")
    ap.add_argument("--browser-channel", choices=["chromium", "chrome", "msedge"],
                    help="携程电脑版使用的浏览器；登录和采集使用相同选项")
    ap.add_argument("--login", metavar="PLATFORM",
                    help="登录指定平台(ctrip-pc=携程电脑版；ctrip=手机版)，完成后回车保存会话")
    args = ap.parse_args()
    if args.cloud and (not args.once or args.login):
        ap.error("--cloud requires --once and cannot be used with --login")
    if args.cloud_platform and not args.cloud:
        ap.error("--cloud-platform requires --cloud")
    if args.preview_db and not args.cloud_platform:
        ap.error("--preview-db requires --cloud-platform")

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"配置文件不存在: {cfg_path}", file=sys.stderr)
        sys.exit(1)
    cfg = load_config(str(cfg_path))
    if args.browser_channel:
        cfg.setdefault("crawler", {})["pc_browser_channel"] = args.browser_channel
        if args.compare:
            cfg.setdefault("comparison", {}).setdefault("crawler", {})["pc_browser_channel"] = args.browser_channel
    send_key = os.environ.pop("SERVERCHAN_SEND_KEY", "")
    if send_key:
        sc = cfg.setdefault("notifier", {}).setdefault("serverchan", {})
        sc.update(enabled=True, send_key=send_key)

    out = cfg.get("output", {})
    logger = setup_logger(out.get("log_path", "logs/monitor.log"))

    # Login is independent of database creation, notification and monitoring.
    if args.login:
        name = args.login.strip().lower()
        platform = "ctrip" if name == "ctrip-pc" else name
        cls = REGISTRY.get(platform)
        if cls is None:
            print(f"未知平台: {name}，可选: {list(REGISTRY) + ['ctrip-pc']}", file=sys.stderr)
            sys.exit(2)
        crawler = cls(cfg.get("crawler", {}), logger)
        if name == "ctrip-pc":
            try:
                crawler.interactive_login_pc()
            except FetchFailure as e:
                print(f"[{e.status}] {e}", file=sys.stderr)
                sys.exit(3)
        else:
            crawler.interactive_login()
        return

    db_path = out.get("db_path", "data/prices.db")
    if args.cloud_platform:
        preview_db = args.preview_db or Path(db_path).with_name(f"{args.cloud_platform}-preview") / "prices.db"
        if preview_db.resolve() == Path(db_path).resolve():
            ap.error("--preview-db must differ from the monitoring database")
        db_path = str(preview_db)
    storage = PriceStorage(db_path)
    notifier = None if args.cloud_platform else build_notifier(cfg.get("notifier"), logger)
    if notifier:
        logger.info("已启用推送: %s", type(notifier).__name__)
    notify_cfg = cfg.get("notifier") or {}
    alerter = Alerter(
        logger,
        notifier=notifier,
        storage=storage,
        push_drop_min=float(notify_cfg.get("push_drop_min", 30)),
        push_rise_min=float(notify_cfg.get("push_rise_min", 50)),
    )

    try:
        job = make_job(cfg, logger, storage, alerter, comparison=args.compare,
                       cloud=args.cloud, cloud_platform=args.cloud_platform)
    except ValueError as error:
        ap.error(str(error))

    if args.once:
        job()
        return

    sched_cfg = cfg.get("schedule", {})
    interval = int(sched_cfg.get("interval_minutes", 30))
    jitter = int(sched_cfg.get("jitter_minutes", 0))
    run_on_start = bool(sched_cfg.get("run_on_start", True))
    daily_times = (cfg.get("comparison") or {}).get("times") if args.compare else None
    if daily_times:
        logger.info("启动联合监控，上海时间 %s，首次立即运行=%s", ", ".join(daily_times), run_on_start)
    else:
        logger.info("启动定时调度，每 %d 分钟一次 (±%d 分钟随机扰动, 首次立即运行=%s)",
                    interval, jitter, run_on_start)
    try:
        run_scheduler(job, interval, run_on_start, jitter_minutes=jitter, daily_times=daily_times)
    except (KeyboardInterrupt, SystemExit):
        logger.info("收到退出信号，停止监控")


if __name__ == "__main__":
    main()
