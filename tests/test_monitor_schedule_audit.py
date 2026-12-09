import unittest
from datetime import date, timedelta

import yaml

from scripts.audit_monitor_schedule import (
    RUN_TITLE_PREFIX,
    WORKFLOW_FILE,
    audit_slots,
    expected_slots,
)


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
