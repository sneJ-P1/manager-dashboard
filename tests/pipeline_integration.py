"""Black-box CLI scenario with real PostgreSQL and PDF files, isolated by test-pipeline.sh."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import closing
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import app
import pipeline_db
import report_data
import report_schedule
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
            "REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org",
            "REPORT_SENDER": "sender@example.org",
            "SMTP_HOST": "relay.example.org",
        }, clear=True))
        (root / "fake.json").touch()
        self.cell_errors = set()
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
            self.assertTrue(url.startswith("https://sheets.googleapis.com/v4/spreadsheets/"))
            self.assertNotIn("/values/", url)
            self.assertIn("effectiveValue(errorValue)", params["fields"])
            self.sheets_calls.append(len(params["ranges"]))
            tabs = defaultdict(list)
            for span in params["ranges"]:
                quoted_tab, addresses = span.rsplit("!", 1)
                tab = quoted_tab[1:-1].replace("''", "'")
                col, row = re.fullmatch(r"([A-Z]+)([0-9]+)", addresses.split(":")[0]).groups()
                start_col = 0
                for letter in col:
                    start_col = start_col * 26 + ord(letter) - ord("A") + 1
                key = self.ranges[span]
                row_data = []
                for row_index, values in enumerate(self.rows[key]):
                    cells = []
                    for col_index, value in enumerate(values):
                        cell = {} if value is None else {"formattedValue": str(value)}
                        if (key, row_index, col_index) in self.cell_errors:
                            cell["effectiveValue"] = {"errorValue": {"type": "REF"}}
                        cells.append(cell)
                    row_data.append({"values": cells})
                tabs[tab].append({
                    "startRow": int(row) - 1, "startColumn": start_col - 1, "rowData": row_data,
                })
            response.json.return_value = {
                "spreadsheetId": url.split("/")[-1],
                "sheets": [{"properties": {"title": title}, "data": data} for title, data in tabs.items()],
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
        self.check_scheduled_reports(monday)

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

    def check_scheduled_reports(self, monday):
        now = datetime.now(TZ).replace(second=0, microsecond=0)
        schedule_path = self.output / "schedule.yml"
        day = report_schedule.DAYS[now.weekday()]
        schedule_path.write_text(f"""version: 1
jobs:
  - id: overview
    name: Test overview
    enabled: true
    day: {day}
    time: "{now:%H:%M}"
    period: current
    recipients: [manager@example.org, deputy@example.org]
  - id: short
    name: Test short
    enabled: true
    day: {day}
    time: "{now:%H:%M}"
    period: current
    object_ids: [pilot-object-01]
    summary_fields: [short_status]
    recipients: [manager@example.org]
""")

        def pretend_relay(message):
            if str(message["To"]) == "deputy@example.org":
                raise report_data.ReportError("smtp_delivery_failed", delivery_uncertain=True)

        with patch.dict(os.environ, {
            "REPORT_SCHEDULE_CONFIG": str(schedule_path), "REPORT_SCHEDULES_ENABLED": "true",
        }), patch("report_schedule._smtp_send", side_effect=pretend_relay) as relay:
            self.cli("report-schedule-check")
            self.cli("report-preview", "--job", "overview", "--week", monday)
            preview, = list(self.output.glob("preview/overview/*/report.pdf"))
            attachments = sorted(preview.parent.glob("*.eml"))
            self.assertEqual(len(attachments), 2)
            for file, recipient in zip(attachments, ("manager@example.org", "deputy@example.org")):
                message = BytesParser(policy=policy.default).parsebytes(file.read_bytes())
                self.assertEqual(message["To"], recipient)
                self.assertEqual(next(message.iter_attachments()).get_payload(decode=True), preview.read_bytes())
            relay.assert_not_called()
            self.cli("report", expected=1)  # old timer cannot send in scheduled mode
            self.cli("report-check", expected=1)
            with patch.object(report_schedule, "_recent_slot", return_value=now), \
                 patch.object(report_schedule, "build_pdf", wraps=report_schedule.build_pdf) as builds:
                with patch("report_schedule.load_report_data", side_effect=report_data.ReportError("report_week_not_ready")):
                    self.cli("report-dispatch", expected=1)
                    relay.assert_not_called()
                    builds.assert_not_called()
                self.cli("report-dispatch", expected=1)  # second address is uncertain, other job still runs
                self.cli("report-dispatch")  # same two slots must not send again
                self.assertEqual(builds.call_count, 2)
                self.assertEqual(
                    [obj["object_id"] for obj in builds.call_args.args[0].objects], ["pilot-object-01"],
                )
            self.assertEqual([str(call.args[0]["To"]) for call in relay.call_args_list],
                             ["manager@example.org", "deputy@example.org", "manager@example.org"])
            overview, _ = report_schedule.load_jobs(schedule_path, smtp=True)
            data = report_data.load_report_data(now.date() - timedelta(days=now.weekday()))
            self.assertFalse(report_schedule._claim(overview, now, data))
            another = replace(overview, id="concurrency-check")
            simultaneous = Barrier(2)

            def try_claim():
                simultaneous.wait(timeout=5)
                return report_schedule._claim(another, now, data)

            with ThreadPoolExecutor(max_workers=2) as executor:
                claims = [executor.submit(try_claim) for _ in range(2)]
                self.assertEqual(sorted(claim.result(timeout=15) for claim in claims), [False, True])
        with patch.dict(os.environ, {"DASHBOARD_DB_USER": "dashboard_reader"}), \
             closing(report_data.db_connect()) as reader, reader.cursor() as cursor:
            cursor.execute("""
                SELECT schedule_id, revision, status, recipient_index FROM v_report_operation_log
                WHERE scheduled_for IS NOT NULL ORDER BY schedule_id, recipient_index
            """)
            self.assertEqual(cursor.fetchall(), [
                ("overview", 1, "accepted_by_relay", 1),
                ("overview", 1, "delivery_unknown", 2),
                ("short", 1, "accepted_by_relay", 1),
            ])
