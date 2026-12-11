"""Check each expected Beijing-time flight-monitor slot against GitHub runs."""

import json
import os
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import yaml

BEIJING = ZoneInfo("Asia/Shanghai")
MAX_DELAY = timedelta(minutes=90)
WORKFLOW_FILE = Path(__file__).resolve().parents[1] / ".github/workflows/monitor.yml"
RUN_TITLE_PREFIX = "Flight Price Monitor / "
EXTERNAL_TITLE_PREFIX = RUN_TITLE_PREFIX + "external "


def expected_slots(workflow, day):
    slots = {}
    for entry in workflow["on"]["schedule"]:
        cron = entry["cron"]
        minute, hour, *days = cron.split()
        if days != ["*", "*", "*"] or entry.get("timezone", "UTC") != "UTC":
            raise ValueError(f"Expected a daily UTC cron for each individual slot: {entry}")
        local_hour = (datetime.combine(day, time(int(hour), int(minute)), UTC)
                      .astimezone(BEIJING).time())
        slots[cron] = datetime.combine(day, local_hour, BEIJING)
    return dict(sorted(slots.items(), key=lambda slot: slot[1]))


def utc_slot(expected):
    return expected.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def actions_json(repository, api_url, token, path):
    request = Request(
        f"{api_url}/repos/{repository}/actions/{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def scheduled_runs(day, repository, api_url, token, *, external=False):
    start = datetime.combine(day, time.min, BEIJING).astimezone(UTC)
    end = start + timedelta(days=1)
    period = f"{start.isoformat()}..{(end - timedelta(seconds=1)).isoformat()}"
    params = urlencode({
        "event": "workflow_dispatch" if external else "schedule",
        "created": period,
        "per_page": 100,
    })
    report = actions_json(
        repository, api_url, token, f"workflows/monitor.yml/runs?{params}",
    )
    runs = report["workflow_runs"]
    if report["total_count"] > len(runs):
        raise RuntimeError("GitHub returned only part of the requested run history")
    return runs


def audit_slots(slots, runs, *, external=False):
    results = []
    for cron, expected in slots.items():
        title = EXTERNAL_TITLE_PREFIX + utc_slot(expected) if external else RUN_TITLE_PREFIX + cron
        matching = [run for run in runs if run["display_title"] == title]
        if not matching:
            results.append((expected, None, "Missing"))
            continue
        for run in matching:
            start = run.get("run_started_at")
            actual = datetime.fromisoformat(start).astimezone(BEIJING) if start else None
            if len(matching) > 1:
                status = "Duplicate"
            elif run.get("conclusion") != "success":
                status = run.get("conclusion") or run["status"]
            elif actual is None:
                status = "Unknown start time"
            elif not timedelta() <= actual - expected <= MAX_DELAY:
                status = "Outside scheduled window"
            else:
                status = "OK"
            results.append((expected, actual, status))
    return results


def main():
    day = datetime.now(BEIJING).date() - timedelta(days=1)
    workflow = yaml.load(WORKFLOW_FILE.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    slots = expected_slots(workflow, day)
    external = os.environ.get("FLIGHT_MONITOR_SCHEDULER") == "external"
    runs = scheduled_runs(day, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_API_URL"],
                          os.environ["GH_TOKEN"], external=external)
    results = audit_slots(slots, runs, external=external)
    lines = [
        f"## Flight monitor schedule audit · {day} (Asia/Shanghai)",
        "",
        "| Scheduled | Started | Status |",
        "| --- | --- | --- |",
    ]
    for expected, actual, status in results:
        start = actual.strftime("%m-%d %H:%M") if actual else "—"
        lines.append(f"| {expected:%H:%M} | {start} | {status} |")
    summary = "\n".join(lines) + "\n"
    print(summary)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(summary)
    return int(any(status != "OK" for _, _, status in results))


if __name__ == "__main__":
    raise SystemExit(main())
