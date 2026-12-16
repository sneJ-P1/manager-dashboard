import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from report_data import ReportError
from report_pdf import TZ
from report_schedule import _recent_slot, _report_week, load_jobs, run_cli


EXAMPLE = """version: 1
jobs:
  - id: weekly
    name: Summary
    enabled: true
    day: mon
    time: "23:45"
    period: previous
    recipients: [a@example.invalid, b@example.invalid]
"""


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "schedule.yml"
        self.path.write_text(EXAMPLE)

    def test_preview_accepts_examples_but_smtp_does_not(self):
        self.assertEqual(len(load_jobs(self.path)[0].recipients), 2)
        with self.assertRaisesRegex(ReportError, "invalid_job_1"):
            load_jobs(self.path, smtp=True)

    def test_rejects_bad_schema_and_duplicate_recipients(self):
        for invalid in (
            EXAMPLE.replace(" b@example.invalid", " A@example.invalid"),
            EXAMPLE.replace('"23:45"', '"24:00"'),
            EXAMPLE.replace("period: previous", "period: current\n    period: previous"),
            EXAMPLE.replace("period: previous", "perod: previous"),
        ):
            with self.subTest(config=invalid):
                self.path.write_text(invalid)
                with self.assertRaises(ReportError):
                    load_jobs(self.path)

    def test_window_and_selected_week_use_the_slot_date(self):
        job, = load_jobs(self.path)
        slot = datetime(2026, 12, 14, 23, 45, tzinfo=TZ)
        self.assertIsNone(_recent_slot(job, datetime(2026, 12, 14, 23, 44, tzinfo=TZ)))
        self.assertEqual(_recent_slot(job, datetime(2026, 12, 15, 0, 14, tzinfo=TZ)), slot)
        self.assertIsNone(_recent_slot(job, datetime(2026, 12, 15, 0, 15, tzinfo=TZ)))
        self.assertEqual(_report_week(job, slot.date()), date(2026, 12, 7))

    def test_dispatch_requires_explicit_smtp_opt_in(self):
        with patch.dict("os.environ", {"REPORT_DELIVERY_MODE": "smtp"}, clear=True), \
             patch("report_schedule.dispatch") as dispatch:
            self.assertEqual(run_cli("report-dispatch", None, None), 1)
            dispatch.assert_not_called()
