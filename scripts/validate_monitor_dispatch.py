"""Validate an external dispatch before starting any live collection."""

import os
import sys
from datetime import UTC, datetime, timedelta

import yaml

from scripts.audit_monitor_schedule import (
    BEIJING,
    EXTERNAL_TITLE_PREFIX,
    MAX_DELAY,
    WORKFLOW_FILE,
    actions_json,
    expected_slots,
    scheduled_runs,
    utc_slot,
)


def validate_slot(value, now):
    scheduled = datetime.fromisoformat(value)
    if scheduled.tzinfo is None:
        raise ValueError("Scheduled time must include UTC timezone")
    workflow = yaml.load(WORKFLOW_FILE.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    slots = expected_slots(workflow, scheduled.astimezone(BEIJING).date())
    if value not in {utc_slot(expected) for expected in slots.values()}:
        raise ValueError("Dispatch does not match a configured UTC slot")
    if not timedelta() <= now - scheduled <= MAX_DELAY:
        raise ValueError("Dispatch is outside the monitoring slot's start window")
    return scheduled.astimezone(BEIJING).date()


def require_unused_slot(value, day):
    if os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        raise ValueError("External runs cannot be rerun. Use the manual workflow for a new query")
    api = (os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_API_URL"], os.environ["GH_TOKEN"])
    run_id = int(os.environ["GITHUB_RUN_ID"])
    for run in scheduled_runs(day, *api, external=True):
        if run["id"] == run_id or run["display_title"] != EXTERNAL_TITLE_PREFIX + value:
            continue
        jobs = actions_json(*api, f"runs/{run['id']}/jobs?filter=all&per_page=100")["jobs"]
        for job in jobs:
            for step in job["steps"]:
                if (step["name"] in ("Query configured Shanghai Osaka round trip once",
                                     "Query configured journeys once")
                        and step.get("started_at") and step.get("conclusion") != "skipped"):
                    raise ValueError(f"Collection already started for this slot in run {run['id']}")


def main():
    value = os.environ["SCHEDULED_FOR"]
    day = validate_slot(value, datetime.now(UTC))
    if sys.argv[1:] == ["--production"]:
        if os.environ.get("PREVIEW") == "true":
            raise ValueError("Use schedule_probe for an external dispatch test")
        require_unused_slot(value, day)
    print(f"External monitor schedule validated for {value}")


if __name__ == "__main__":
    main()
