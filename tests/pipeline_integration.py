"""Black-box CLI scenario with real PostgreSQL and PDF files, isolated by test-pipeline.sh."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

import app
import pipeline_db
import report_data
import sheets_source
from report_pdf import TZ


@unittest.skipUnless(os.getenv("PIPELINE_TEST_DB") == "isolated", "use scripts/test-pipeline.sh")
class PipelineTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.layout_file = root / "layout.json"
        self.output = root / "output"
        self.enterContext(patch.dict(os.environ, {
            "DASHBOARD_DB_HOST": "127.0.0.1",
            "DASHBOARD_DB_PASSWORD": "test",
            "SOURCE_LAYOUT_FILE": str(self.layout_file),
            "STATUS_SPREADSHEET_ID": "cards",
            "MAIL_REGISTER_SPREADSHEET_ID": "letters",
            "GOOGLE_SERVICE_ACCOUNT_FILE": str(root / "fake.json"),
            "REPORT_OUTPUT_DIR": str(self.output),
            "REPORT_DELIVERY_MODE": "smtp",
            "REPORT_RECIPIENT": "manager@example.org",
            "REPORT_SENDER": "sender@example.org",
            "SMTP_HOST": "relay.example.org",
        }, clear=True))
        (root / "fake.json").touch()
        self.layout = json.loads(Path(__file__).with_name("source-layout.json").read_text())
        self.layout_file.write_text(json.dumps(self.layout))
        self.rows = {
            "mail.headers": [sheets_source.EXPECTED_MAIL_HEADERS],
            "mail.current_header": [["Объект"]],
        }
        for i, card in enumerate(self.layout["objects"]):
            rows = [[f"Поле {n}", ""] for n in range(card["last_row"])]
            rows[0][0] = f"Объект {i}"
            rows[1][1] = "05.12.2026"
            rows[2][1] = "В работе"
            rows[3][1] = "Требует внимания" if i == 0 else "Позже требует внимания"
            self.rows[f"status.{card['id']}"] = rows
        for section in self.layout["mail"]["sections"]:
            self.rows[f"mail.{section['key']}"] = [
                ["вх", str(n), "05.12.2026", "А", "Б", "Письмо", "", "", f"Объект {n % 2}"]
                for n in range(section["first_row"], section["last_row"] + 1)
            ]
        self.ranges = {s.range_a1: s.key for s in sheets_source.range_specs(self.layout)}
        self.sheets_calls = []
        session = Mock()
        session.get.side_effect = self.fake_get
        self.enterContext(patch("sheets_source.google_session", return_value=session))
        self.smtp = self.enterContext(patch("report._smtp_send"))
        conn = pipeline_db.db_connect()
        self.addCleanup(conn.close)
        conn.autocommit = True
        self.cursor = conn.cursor()
        self.assertEqual(self.query("SELECT count(*) FROM source_ingest_run"), [(0,)])

    def fake_get(self, url, *, params, timeout):
        response = Mock(ok=True, status_code=200)
        if "ranges" in params:
            self.assertTrue(url.endswith("/values:batchGet"))
            self.sheets_calls.append(len(params["ranges"]))
            response.json.return_value = {
                "spreadsheetId": url.split("/")[-2],
                "valueRanges": [{"range": r, "values": self.rows[self.ranges[r]]} for r in params["ranges"]],
            }
        else:
            response.json.return_value = {"modifiedTime": "2026-12-05T00:00:00Z"}
        return response

    def query(self, sql):
        self.cursor.execute(sql)
        return self.cursor.fetchall()

    def cli(self, *args, expected=0):
        with patch.object(sys, "argv", ["app.py", *args]):
            self.assertEqual(app.main(), expected, args)

    def test_from_poll_to_report_and_rollback(self):
        today = datetime.now(TZ).date()
        monday = (today - timedelta(days=today.weekday())).isoformat()
        publish = ("publish", "--week", monday, "--as-of-date", today.isoformat())
        mail_rows = "SELECT number, xmin::text, updated_at FROM mail_current ORDER BY number"
        self.cli("once")
        self.assertEqual(self.sheets_calls, [2, 4])
        # Imported installations can have a noncanonical, valid legacy ID.
        self.cursor.execute("UPDATE mail_current SET mail_id = 'legacy-id' WHERE number = '5'")
        first = self.query(mail_rows)
        self.assertEqual(len(first), 9)
        self.cli("once")
        self.assertEqual(self.query(mail_rows), first)
        self.cli(*publish)
        self.assertEqual(self.query("""
            SELECT (SELECT count(*) FROM weekly_object_snapshot),
                   (SELECT count(*) FROM weekly_status_block_snapshot),
                   (SELECT count(*) FROM weekly_mail_snapshot)
        """), [(2, 41, 9)])
        # Fingerprint captured by publishing this fixture on 4918f42.
        self.assertEqual(self.query("SELECT content_hash FROM weekly_snapshot"), [
            ("371c7d11b16226144d16ee1dcefa1337cd46b3d3507e46904513aadcbfc95c02",)
        ])
        self.cli("report-check")
        self.cli("report", "--sample")
        pdf = (self.output / "pdf/sample-weekly-object-report.pdf").read_bytes()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        email = (self.output / "email/sample-weekly-object-report.eml").read_bytes()
        message = BytesParser(policy=policy.default).parsebytes(email)
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), pdf)
        self.smtp.assert_not_called()

        # Later edits invalidate even a successful preflight; no reservation or SMTP.
        letter = self.rows["mail.main"][0]
        letter[7] = "Правка"
        self.cli("once")
        self.assertEqual(len(set(first) - set(self.query(mail_rows))), 1)
        self.assertEqual(self.query("SELECT mail_id FROM mail_current WHERE number = '5'"), [("legacy-id",)])
        self.cli("report", expected=1)
        self.smtp.assert_not_called()
        self.assertFalse((self.output / "log/delivery-reservations").exists())

        # Reverting the edit and revalidating the same revision must not wedge delivery.
        letter[7] = ""
        self.cli("once")
        self.cli("report-check", expected=1)
        self.cli(*publish)
        self.assertEqual(self.query("SELECT revision FROM weekly_snapshot"), [(1,)])
        self.cli("report-check")
        self.cli("report")
        self.smtp.assert_called_once()

        # A layout-only change also invalidates the last verification.
        self.layout["mail"]["sections"][0]["minimum_rows"] = 5
        self.layout_file.write_text(json.dumps(self.layout))
        self.cli(*publish, expected=1)
        self.cli("once")
        self.assertEqual(report_data.load_report_readiness()["Изменились после публикации"], 2)
        self.rows["mail.main"][0] = []
        with self.assertLogs("dashboard_ingest", level="WARNING") as logs:
            self.cli("once", expected=1)
        token = re.search("confirmation=([a-f0-9]{64})", logs.output[0]).group(1)
        self.assertEqual(len(self.query(mail_rows)), 9)
        self.rows["mail.main"][1][7] = "Другая правка"
        self.cli("once", "--confirm-removals", token, expected=1)
        self.assertEqual(len(self.query(mail_rows)), 9)
        self.rows["mail.main"][1][7] = ""
        self.cli("once", "--confirm-removals", token)
        self.assertEqual(len(self.query(mail_rows)), 8)
        self.cli(*publish)
        self.assertEqual(report_data.load_report_readiness()["Ревизия"], 2)
        self.cli("rollback", "--week", monday, "--revision", "1", "--reason", "Тест")
        self.cli("report-check", expected=1)
        self.assertEqual(report_data.load_report_readiness()["Ревизия"], 1)

        # A failed write after a card update cannot leave a mixed snapshot.
        self.rows["status.pilot-object-01"][2][1] = "Новый"
        with patch("polling.apply_mail_delta", side_effect=RuntimeError):
            self.cli("once", expected=1)
        self.assertEqual(self.query("SELECT DISTINCT short_status FROM object_current"), [("В работе",)])
        self.cursor.execute("""
            UPDATE source_state SET last_success_at = last_success_at - interval '31 minutes'
            WHERE source_key = 'mail_register'
        """)
        health = report_data.load_report_readiness()
        self.assertEqual((health["Свежих источников"], health["Устаревших источников"]), (1, 1))
        self.cli(*publish, expected=1)
        self.cli("report", "--week", monday, expected=1)
        self.smtp.assert_called_once()

        with patch.dict(os.environ, {"SOURCE_FORMAT": "mtp-v2", "MTP_SPREADSHEET_ID": "pilot"}):
            with self.assertLogs("dashboard_ingest", level="ERROR") as logs:
                self.cli("once", expected=1)
            self.assertIn("source_format_migration_required", logs.output[0])
