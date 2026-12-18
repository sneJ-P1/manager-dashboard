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

        self.check_explicit_legacy_letter_links(seed, current_publish)

    def check_explicit_legacy_letter_links(self, seed, current_publish):
        # Switch only the representation of the accepted letters: use the same
        # two books and normal CLI, but match the original A:H sheet by explicit ID.
        before = seed.query("SELECT mail_id, object_id FROM mail_current ORDER BY mail_id")
        published = seed.query("SELECT * FROM published_snapshot ORDER BY report_week")
        history_query = """
            SELECT report_week, mail.mail_id, mail.object_id, mail.number
            FROM published_snapshot AS published
            JOIN weekly_mail_snapshot AS mail USING (snapshot_id)
            ORDER BY report_week, mail.mail_id
        """
        published_mail = seed.query(history_query)
        object_ids = {f"Объект {index}": card["id"] for index, card in enumerate(seed.layout["objects"])}
        links = []
        for section in seed.layout["mail"]["sections"]:
            key = section["key"]
            values = seed.rows[f"mail.{key}"]
            for index, row in enumerate(values):
                if row:
                    links.append({"section": key, "direction": row[0], "number": row[1],
                                  "object_id": object_ids[row[8]]})
                values[index] = row[:8] if row else ["вх"] + [""] * 7
        seed.layout["mail"]["object_links"] = links
        seed.layout_file.write_text(json.dumps(seed.layout))
        seed.rows["mail.headers"] = [seed.rows["mail.headers"][0][:8]]
        seed.rows.pop("mail.current_header")
        seed.ranges = {spec.range_a1: spec.key for spec in fixture.sheets_source.range_specs(seed.layout)}
        seed.cli("once")
        self.assertEqual(seed.query("SELECT mail_id, object_id FROM mail_current ORDER BY mail_id"), before)
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)
        self.assertEqual(seed.query(history_query), published_mail)

        # A newly filled row with no mapping is not silently discarded or guessed.
        placeholder = seed.rows["mail.main"][0]
        seed.rows["mail.main"][0] = ["вх", "00999", "05.12.2026", "А", "Б", "Письмо", "", ""]
        seed.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "mail_object_not_found")
        seed.cli(*current_publish, expected=1)
        self.assertEqual(seed.query("SELECT mail_id, object_id FROM mail_current ORDER BY mail_id"), before)
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)
        self.assertEqual(seed.query(history_query), published_mail)

        # A formerly populated row that becomes a direction-only placeholder
        # still counts as a removal. A valid but stale mapping cannot hide it.
        seed.rows["mail.main"][0] = placeholder
        seed.rows["mail.main"][1] = placeholder
        seed.layout["mail"]["sections"][0]["minimum_rows"] = 4
        seed.layout_file.write_text(json.dumps(seed.layout))
        with self.assertLogs("dashboard_ingest", level="WARNING") as errors:
            seed.cli("once", expected=1)
        token = re.search(r"confirmation=([a-f0-9]{64})", "\n".join(errors.output))[1]
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "source_removal_requires_confirmation")
        seed.cli(*current_publish, expected=1)
        self.assertEqual(seed.query("SELECT mail_id, object_id FROM mail_current ORDER BY mail_id"), before)
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)
        self.assertEqual(seed.query(history_query), published_mail)

        seed.cli("once", "--confirm-removals", token)
        self.assertIsNone(report_data.load_report_readiness()["source_validation_error_code"])
        self.assertEqual(seed.query("SELECT count(*) FROM mail_current"), [(7,)])
        self.assertEqual(seed.query("SELECT * FROM published_snapshot ORDER BY report_week"), published)
        self.assertEqual(seed.query(history_query), published_mail)
        seed.smtp.assert_called_once()
