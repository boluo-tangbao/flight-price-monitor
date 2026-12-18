import json
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import yaml

from scripts.audit_monitor_schedule import (
    EXTERNAL_TITLE_PREFIX,
    RUN_TITLE_PREFIX,
    WORKFLOW_FILE,
    audit_slots,
    expected_slots,
    utc_slot,
)
from scripts.validate_monitor_dispatch import require_unused_slot, validate_slot


class MonitorScheduleAuditTests(unittest.TestCase):
    def setUp(self):
        workflow = yaml.load(WORKFLOW_FILE.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.slots = expected_slots(workflow, date(2026, 12, 9))

    def make_run(self, cron, delay=0, conclusion="success"):
        return {
            "display_title": RUN_TITLE_PREFIX + cron,
            "run_started_at": (self.slots[cron] + timedelta(minutes=delay)).isoformat(),
            "status": "completed",
            "conclusion": conclusion,
        }

    def test_detects_the_missing_middle_slots(self):
        first, _, _, last = self.slots
        runs = [self.make_run(first, delay=28), self.make_run(last, delay=17)]
        self.assertEqual(
            [status for _, _, status in audit_slots(self.slots, runs)],
            ["OK", "Missing", "Missing", "OK"],
        )

    def test_reports_failed_duplicate_and_late_runs(self):
        first, second, third, last = self.slots
        runs = [
            self.make_run(first, conclusion="failure"),
            self.make_run(second, delay=91),
            self.make_run(third),
            self.make_run(third),
            self.make_run(last),
        ]
        self.assertEqual(
            [status for _, _, status in audit_slots(self.slots, runs)],
            ["failure", "Outside scheduled window", "Duplicate", "Duplicate", "OK"],
        )

    def test_external_midnight_slot_uses_previous_utc_date(self):
        cron, scheduled = next(iter(self.slots.items()))
        slot = utc_slot(scheduled)
        self.assertEqual(slot, "2026-12-08T16:25:00Z")
        self.assertEqual(validate_slot(slot, scheduled), date(2026, 12, 9))
        with self.assertRaisesRegex(ValueError, "outside"):
            validate_slot(slot, scheduled + timedelta(minutes=91))
        with self.assertRaisesRegex(ValueError, "configured UTC slot"):
            validate_slot("2026-12-08T16:26:00Z", scheduled)

        run = self.make_run(cron)
        run["display_title"] = EXTERNAL_TITLE_PREFIX + slot
        probe = self.make_run(cron)
        probe["display_title"] = RUN_TITLE_PREFIX + "probe " + slot
        self.assertEqual(
            [status for _, _, status in audit_slots(self.slots, [run, probe], external=True)],
            ["OK", "Missing", "Missing", "Missing"],
        )

    def test_worker_cron_matches_github_slots_and_defaults_to_probe(self):
        config_path = WORKFLOW_FILE.parents[2] / "deploy/cloudflare-scheduler/wrangler.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        cron, = config["triggers"]["crons"]
        minute, hours, *days = cron.split()
        self.assertEqual(
            {" ".join((minute, hour, *days)) for hour in hours.split(",")},
            set(self.slots),
        )
        self.assertEqual(config["vars"]["SCHEDULE_PROBE"], "true")

    @patch.dict("os.environ", {
        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "2", "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_API_URL": "https://api.github.com", "GH_TOKEN": "mock-token",
    })
    @patch("scripts.validate_monitor_dispatch.actions_json")
    @patch("scripts.validate_monitor_dispatch.scheduled_runs")
    def test_duplicate_rejected_only_after_previous_collection_started(self, runs, get_jobs):
        scheduled = next(iter(self.slots.values()))
        slot = utc_slot(scheduled)
        title = EXTERNAL_TITLE_PREFIX + slot
        runs.return_value = [{"id": 1, "display_title": title}, {"id": 2, "display_title": title}]
        step = {"name": "Query configured Shanghai Osaka round trip once",
                "started_at": scheduled.isoformat(), "conclusion": "skipped"}
        get_jobs.return_value = {"jobs": [{"steps": [step]}]}
        require_unused_slot(slot, scheduled.date())
        step["conclusion"] = "success"
        with self.assertRaisesRegex(ValueError, "already started"):
            require_unused_slot(slot, scheduled.date())
        step["name"] = "Query configured journeys once"
        with self.assertRaisesRegex(ValueError, "already started"):
            require_unused_slot(slot, scheduled.date())
