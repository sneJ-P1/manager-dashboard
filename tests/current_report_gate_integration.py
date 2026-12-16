"""Fresh-data gate with the actual CLI and PostgreSQL; run in its own empty test DB."""
from __future__ import annotations

import json
import os
import re
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

import requests

import pipeline_integration as fixture
import report_data
import report_schedule
from report_pdf import TZ


class CurrentReportGateTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("PIPELINE_TEST_DB") == "isolated", "use disposable PostgreSQL")
    def test_gate_requires_successful_poll_and_does_not_change_published_history(self):
        seed = fixture.PipelineTests()
        self.addCleanup(seed.doCleanups)
        seed.setUp()

        today = datetime.now(TZ).date()
        monday = today - timedelta(days=today.weekday())
        previous = monday - timedelta(days=7)
        current_publish = ("publish", "--week", monday.isoformat(), "--as-of-date", today.isoformat())
        prior_publish = ("publish", "--week", previous.isoformat(), "--as-of-date", previous.isoformat())
        seed.cli("once")
        seed.cli(*prior_publish)
        seed.cli(*current_publish)
        seed.cli("report-check")

        # A transport failure does not invalidate a still-fresh accepted poll.
        with patch("sheets_source.SheetsReader._get", side_effect=requests.Timeout):
            seed.cli("once", expected=1)
        self.assertIsNone(report_data.load_report_readiness()["source_validation_error_code"])
        seed.cli(*current_publish)
        seed.cli("report-check")

        # A structurally invalid import does; data and the published pointer remain intact.
        published = seed.query("SELECT * FROM published_snapshot ORDER BY report_week")
        valid_header = seed.rows["mail.headers"]
        seed.rows["mail.headers"] = [["wrong header"]]
        seed.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "mail_register_header_mismatch")
        self.assertEqual(seed.query("SELECT count(*) FROM object_current"), [(2,)])
        self.assertEqual(seed.query("SELECT count(*) FROM mail_current"), [(9,)])
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)
        with self.assertLogs("dashboard_ingest", level="ERROR") as errors:
            seed.cli(*current_publish, expected=1)
        self.assertIn("snapshot_source_validation_failed", "\n".join(errors.output))
        with redirect_stdout(StringIO()) as checks:
            seed.cli("report-check", expected=1)
            seed.cli("report", expected=1)
        self.assertEqual(checks.getvalue().count("report_source_validation_failed"), 2)
        seed.smtp.assert_not_called()

        # A subsequent network failure is not a successful import and cannot clear the gate.
        with patch("sheets_source.SheetsReader._get", side_effect=requests.Timeout):
            seed.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "mail_register_header_mismatch")
        seed.cli("report", "--week", previous.isoformat())
        seed.smtp.assert_called_once()

        # Repairing the workbook without changing data clears the validation error.
        seed.rows["mail.headers"] = valid_header
        seed.cli("once")
        seed.cli("report-check")
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)

        # A typed spreadsheet error also blocks actual scheduled SMTP, not just legacy preflight.
        schedule_config = seed.output.parent / "test-schedules.yml"
        now = datetime.now(TZ).replace(second=0, microsecond=0)
        schedule_config.write_text(json.dumps({"version": 1, "jobs": [{
            "id": "current-summary", "name": "Current summary", "enabled": True,
            "day": report_schedule.DAYS[now.weekday()], "time": now.strftime("%H:%M"),
            "period": "current", "recipients": ["manager@example.org"],
        }]}))
        cell = ("status.pilot-object-01", 2, 1)
        seed.cell_errors.add(cell)
        seed.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "google_cell_error")
        with patch.dict(os.environ, {
            "REPORT_SCHEDULES_ENABLED": "true", "REPORT_SCHEDULE_CONFIG": str(schedule_config),
        }), patch("report_schedule._recent_slot", return_value=now), \
             patch("report_schedule._smtp_send") as scheduled_smtp:
            seed.cli("report-dispatch", expected=1)
            scheduled_smtp.assert_not_called()
            seed.cell_errors.clear()
            seed.cli("once")
            seed.cli("report-dispatch")
            scheduled_smtp.assert_called_once()
        self.assertIsNone(report_data.load_report_readiness()["source_validation_error_code"])

        # A missing row is valid structurally but must not be used until its exact fingerprint is approved.
        seed.layout["mail"]["sections"][0]["minimum_rows"] = 5
        seed.layout_file.write_text(json.dumps(seed.layout))
        seed.rows["mail.main"][0] = []
        with self.assertLogs("dashboard_ingest", level="WARNING") as errors:
            seed.cli("once", expected=1)
        token = re.search(r"confirmation=([a-f0-9]{64})", "\n".join(errors.output))[1]
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "source_removal_requires_confirmation")
        with self.assertLogs("dashboard_ingest", level="ERROR") as errors:
            seed.cli(*current_publish, expected=1)
        self.assertIn("snapshot_source_validation_failed", "\n".join(errors.output))
        self.assertEqual(seed.query("SELECT count(*) FROM mail_current"), [(9,)])
        seed.cli("once", "--confirm-removals", token)
        self.assertIsNone(report_data.load_report_readiness()["source_validation_error_code"])
        with redirect_stdout(StringIO()) as checks:
            seed.cli("report-check", expected=1)
        self.assertIn("report_data_changed_since_publication", checks.getvalue())
        seed.cli(*current_publish)
        seed.cli("report-check")
        self.assertEqual(seed.query("SELECT count(*) FROM mail_current"), [(8,)])
        seed.smtp.assert_called_once()
