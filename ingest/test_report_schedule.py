import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from report_data import ReportError
from report_pdf import TZ
from report_schedule import WINDOW, _recent_slot, _report_week, dispatch, load_jobs, run_cli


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
        with patch.dict("os.environ", {"REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org"}, clear=True), \
             self.assertRaisesRegex(ReportError, "invalid_job_1"):
            load_jobs(self.path, smtp=True)

    def test_smtp_schedule_allowlist_ignores_disabled_jobs_but_not_subdomains(self):
        config = EXAMPLE.replace("a@example.invalid", "a@EXAMPLE.ORG").replace("b@example.invalid", "b@sub.example.org")
        self.path.write_text(config)
        with patch.dict("os.environ", {"REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org"}, clear=True):
            with self.assertRaisesRegex(ReportError, "report_recipient_domain_denied_job_1"):
                load_jobs(self.path, smtp=True)
            self.path.write_text(config.replace("enabled: true", "enabled: false"))
            self.assertFalse(load_jobs(self.path, smtp=True)[0].enabled)
        self.path.write_text(config)
        with patch.dict("os.environ", {"REPORT_ALLOWED_RECIPIENT_DOMAINS": "EXAMPLE.ORG, sub.example.org"}):
            self.assertEqual(load_jobs(self.path, smtp=True)[0].recipients, ("a@EXAMPLE.ORG", "b@sub.example.org"))

    def test_live_config_check_and_dispatch_require_allowlist_before_other_actions(self):
        self.path.write_text(EXAMPLE.replace("example.invalid", "example.org"))
        with patch.dict("os.environ", {
            "REPORT_DELIVERY_MODE": "smtp", "REPORT_SCHEDULES_ENABLED": "true",
            "REPORT_SCHEDULE_CONFIG": str(self.path),
        }, clear=True), patch("report_schedule.dispatch") as run, patch("report_schedule._smtp_settings") as smtp:
            for command in ("report-schedule-check", "report-dispatch"):
                with self.assertLogs("dashboard_report", "ERROR") as logs:
                    self.assertEqual(run_cli(command, None, None), 1)
                self.assertIn("report_recipient_domains_required", logs.output[0])
            run.assert_not_called()
            smtp.assert_not_called()

    def test_preview_works_without_allowlist_even_if_scheduled_delivery_is_enabled(self):
        with patch.dict("os.environ", {
            "REPORT_DELIVERY_MODE": "smtp", "REPORT_SCHEDULES_ENABLED": "true",
            "REPORT_SCHEDULE_CONFIG": str(self.path),
        }, clear=True), patch("report_schedule.load_report_data"), \
             patch("report_schedule._deliver", return_value=0) as deliver:
            self.assertEqual(run_cli("report-preview", "weekly", date(2026, 12, 7)), 0)
        self.assertFalse(deliver.call_args.kwargs["live"])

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

    def setup_dispatch(self):
        self.path.write_text(EXAMPLE.replace("example.invalid", "example.org"))
        self.job, = load_jobs(self.path)
        self.output = self.path.parent / "output"
        self.slot = datetime(2026, 12, 14, 23, 45, tzinfo=TZ)
        self.clock = self.enterContext(patch("report_schedule.datetime", wraps=datetime))
        self.clock.now.return_value = self.slot + timedelta(minutes=2)
        self.enterContext(patch.dict("os.environ", {"REPORT_SENDER": "sender@example.org"}, clear=True))
        self.enterContext(patch("report_schedule.load_report_data", return_value=SimpleNamespace(
            report_week=date(2026, 12, 7), as_of_date=None, objects=[], revision=3,
        )))
        self.enterContext(patch("report_schedule.build_pdf", return_value=1))
        self.existing = self.enterContext(patch("report_schedule._slot_is_claimed", side_effect=[False, True]))
        self.claim = self.enterContext(patch("report_schedule._claim", return_value=True))
        self.smtp = self.enterContext(patch("report_schedule._smtp_send"))

    def test_failure_of_both_audit_sinks_returns_error_without_replaying_slot(self):
        self.setup_dispatch()
        for sink in ("_append_log", "_append_db_log"):
            self.enterContext(patch(f"report.{sink}", side_effect=OSError("synthetic failure")))
        with self.assertLogs("dashboard_report", "ERROR") as logs:
            self.assertEqual(dispatch([self.job], self.output), 1)
        self.assertIn("report_jsonl_log_write_failed", str(logs.output))
        self.assertIn("report_database_log_write_failed", str(logs.output))
        self.assertEqual(self.smtp.call_count, 2)
        self.assertEqual(len(list(self.output.glob("smtp/weekly/*/*.eml"))), 2)
        self.assertEqual(dispatch([self.job], self.output), 0)
        self.assertEqual(self.smtp.call_count, 2)
        self.claim.assert_called_once()

    def test_one_audit_sink_failure_falls_back_to_jsonl(self):
        self.setup_dispatch()
        with patch("report._append_db_log", side_effect=OSError("synthetic failure")), \
             self.assertLogs("dashboard_report", "ERROR"):
            self.assertEqual(dispatch([self.job], self.output), 0)
        records = [json.loads(line) for line in (self.output / "log/report-deliveries.jsonl").read_text().splitlines()]
        self.assertEqual([r["status"] for r in records], ["accepted_by_relay", "accepted_by_relay"])
        self.assertTrue(all(r["smtp_accepted"] and not r["delivery_confirmed"] for r in records))

    def test_claim_that_completes_at_cutoff_cannot_start_smtp(self):
        self.setup_dispatch()

        def claim(*_):
            self.clock.now.return_value = self.slot + WINDOW
            return True

        self.claim.side_effect = claim
        with patch("report._append_db_log") as database:
            self.assertEqual(dispatch([self.job], self.output), 1)
        self.smtp.assert_not_called()
        self.claim.assert_called_once()
        self.assertEqual(len(list(self.output.glob("smtp/weekly/*/*.eml"))), 2)
        self.assertEqual(database.call_count, 2)
        for call in database.call_args_list:
            record = call.args[0]
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["error_code"], "report_schedule_window_expired_after_claim")
            self.assertFalse(record["smtp_attempted"])
            self.assertFalse(record["smtp_accepted"])
