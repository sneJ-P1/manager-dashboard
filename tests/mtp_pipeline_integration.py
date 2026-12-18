"""MTP v2 end-to-end acceptance with mock Google and a real disposable database."""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import app
import mtp_source
import pipeline_db
import report_data
from report_pdf import TZ


def cell(value):
    fmt = {}
    if isinstance(value, date):
        fmt["effectiveFormat"] = {"numberFormat": {"type": "DATE"}}
        ext = {"numberValue": (value - mtp_source.SHEETS_EPOCH).days}
    elif isinstance(value, int):
        ext = {"numberValue": value}
    elif isinstance(value, dict):
        return value
    elif value is None:
        return {}
    else:
        ext = {"stringValue": value}
    return dict(userEnteredValue=ext, effectiveValue=ext, **fmt)


@unittest.skipUnless(os.getenv("PIPELINE_TEST_DB") == "isolated", "use scripts/test-pipeline.sh mtp-v2")
class MtpPipelineTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "fake.json").touch()
        self.output = root / "output"
        self.enterContext(patch.dict(os.environ, {
            "DASHBOARD_DB_HOST": "127.0.0.1",
            "DASHBOARD_DB_PORT": os.getenv("PGPORT", "5432"),
            "DASHBOARD_DB_PASSWORD": "test",
            "GOOGLE_SERVICE_ACCOUNT_FILE": str(root / "fake.json"),
            "REPORT_OUTPUT_DIR": str(self.output),
            "SOURCE_FORMAT": "mtp-v2",
            "MTP_SPREADSHEET_ID": "pilot",
        }, clear=True))
        self.now = date(2026, 12, 16)
        due = self.now - timedelta(days=1)
        self.attribute_text = "Источник <метка> & текст"
        self.html_attribute = "<span>Источник &lt;метка&gt; &amp; текст</span>"
        self.url = "https://example.org/item?first=1&second=2"
        self.html_url = "<span>https://example.org/item?first=1&amp;second=2</span>"
        self.rows = {
            "Объекты": [
                ["a", "Первый", self.attribute_text, self.now, "Нужно решение", "Описание", self.attribute_text,
                 self.attribute_text, self.attribute_text, "Да", None, None],
                ["b", "Архив", "Владелец", self.now, "Нужно решение", "Описание", "Старый вопрос",
                 "Подготовка", None, "Нет", None, None],
            ],
            "Письма": [
                ["m1", "a", "вх", "0007", self.now, "Входящее", "Да", "От", "Кому",
                 "Основные письма", None, None, self.url],
                ["m2", "a", "исх", "0007", self.now, "Частичный ответ", "Нет", "От", "Кому",
                 "Текущая переписка", "m1", None, None],
            ],
            "Контроль": [
                ["t1", "a", "Проверить", "Первый исполнитель", due, "Открыто", "Обязательство",
                 "m1", None, None, None],
                ["t2", "a", "Ответить", "Второй исполнитель", self.now, "Открыто", "Обязательство",
                 "m1", None, None, None],
                ["t3", "b", "Архивное", "Ответственный", None, "Открыто", "Обязательство",
                 None, None, None, None],
                ["t4", "a", "Черновик плана", "Ответственный", due, "Открыто", "План",
                 None, None, None, None],
            ],
            "Блоки": [
                ["x1", "a", self.attribute_text, "Одинаковый заголовок", "Содержимое", 3, self.url],
                ["x2", "a", "Другое", "Одинаковый заголовок", "Другой текст", 1, None],
            ],
        }
        lists = {**mtp_source.FIXED, "stage": {"Подготовка", self.attribute_text},
                 "block_kind": {"Другое", self.attribute_text}}
        self.headers = {key: [k.rstrip("?") for k in spec.split()] for key, spec in mtp_source.FIELDS.items()}
        self.headers["Справочники"] = list(lists)
        self.rows["Справочники"] = [[values[i] if i < len(values) else None for values in map(sorted, lists.values())]
                                   for i in range(max(map(len, lists.values())))]
        self.sheet_calls = 0
        mocked = Mock()
        mocked.get.side_effect = self.fake_get
        self.enterContext(patch("sheets_source.google_session", return_value=mocked))
        self.smtp = self.enterContext(patch("report._smtp_send"))
        conn = pipeline_db.db_connect()
        self.addCleanup(conn.close)
        conn.autocommit = True
        self.cursor = conn.cursor()
        self.assertEqual(self.query("SELECT count(*) FROM source_ingest_run"), [(0,)])

    def fake_get(self, url, *, params, timeout):
        response = Mock(ok=True, status_code=200)
        if "ranges" in params:
            self.sheet_calls += 1
            self.assertTrue(url.endswith("/spreadsheets/pilot"))
            self.assertEqual(len(params["ranges"]), 6)
            sheets = [{
                "properties": {"title": "Начало"},
                "data": [{"startRow": 1, "startColumn": 1, "rowData": [{"values": [cell("mtp-2.0")]}]}],
            }]
            for name, head in self.headers.items():
                values = [head, [f"Подпись {field}" for field in head], *self.rows[name]]
                sheets.append({
                    "properties": {"title": name},
                    "data": [{"rowData": [{"values": [cell(value) for value in row]} for row in values]}],
                })
            response.json.return_value = {"spreadsheetId": "pilot", "sheets": sheets}
        else:
            response.json.return_value = {"modifiedTime": "2026-12-16T00:00:00Z"}
        return response

    def query(self, sql, cursor=None):
        cursor = cursor or self.cursor
        cursor.execute(sql)
        return cursor.fetchall()

    def cli(self, *args, expected=0):
        stream = StringIO()
        with patch.object(sys, "argv", ["app.py", *args]), redirect_stdout(stream):
            self.assertEqual(app.main(), expected, (args, stream.getvalue()))
        return stream.getvalue()

    def assert_display_contract(self, cursor, monday):
        attrs = (self.html_attribute,) * 4
        self.assertEqual(self.query(
            'SELECT "Ответственный", "Этап", "Нужно решить", "Риск" FROM v_manager_object_current', cursor,
        ), [attrs])
        detail, = self.query(
            """SELECT "Название", "Ответственный", "Этап", "Нужно решить", "Риск", "В портфеле"
               FROM v_manager_object_detail_by_week WHERE object_id = 'a'""", cursor,
        )
        self.assertTrue(detail[0].startswith('<a href="/superset/dashboard/object-detail/?native_filters='))
        self.assertIn(monday, detail[0])
        self.assertEqual(detail[1:], (*attrs, "Да"))
        self.assertEqual(self.query(
            'SELECT object_id, "В портфеле" FROM v_manager_object_detail_by_week ORDER BY object_id', cursor,
        ), [("a", "Да"), ("b", "Нет")])
        self.assertEqual(self.query(
            '''SELECT "Тип блока", "Ссылка" FROM v_manager_status_detail_by_week WHERE position = 2''',
            cursor,
        ), [(self.html_attribute, self.html_url)])
        self.assertEqual(self.query(
            'SELECT mail_id, "Нужен ответ", "Ответ на письмо", "Ссылка" '
            'FROM v_manager_mail_detail_by_week ORDER BY mail_id', cursor,
        ), [("m1", "Да", None, self.html_url), ("m2", "Нет", "m1", None)])
        self.assertEqual(self.query(
            '''SELECT mail_id, source_attributes ->> 'url' FROM v_mail_by_week ORDER BY mail_id''',
            cursor,
        ), [("m1", self.url), ("m2", None)])

    def assert_rejection_gate(self, publish, formula):
        published = self.query("SELECT * FROM published_snapshot")
        accepted = self.query("SELECT source_key, last_run_id FROM source_state ORDER BY source_key")
        before = self.rows["Письма"][0][3]
        self.rows["Письма"][0][3] = formula
        self.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "mtp_formula_or_error")
        # A transient network failure is not an accepted poll and cannot undo the rejection.
        with patch("sheets_source.SheetsReader._get", side_effect=requests.Timeout):
            self.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "mtp_formula_or_error")
        with self.assertLogs("dashboard_ingest", level="ERROR") as errors:
            self.cli(*publish, expected=1)
        self.assertIn("snapshot_source_validation_failed", "\n".join(errors.output))
        self.assertIn("report_source_validation_failed", self.cli("report-check", expected=1))
        with patch.dict(os.environ, {
            "REPORT_DELIVERY_MODE": "smtp",
            "REPORT_RECIPIENT": "manager@example.org",
            "REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org",
            "REPORT_SENDER": "sender@example.org",
            "SMTP_HOST": "relay.example.org",
        }):
            self.assertIn("report_source_validation_failed", self.cli("report", expected=1))
        self.smtp.assert_not_called()
        self.assertEqual(self.query("SELECT * FROM published_snapshot"), published)
        self.assertEqual(self.query("SELECT source_key, last_run_id FROM source_state ORDER BY source_key"), accepted)

        with patch.dict(os.environ, {"SOURCE_FORMAT": "unknown"}):
            self.cli("once", expected=1)
        self.assertEqual(report_data.load_report_readiness()["source_validation_error_code"], "source_format_invalid")
        self.rows["Письма"][0][3] = before
        self.cli("once")
        self.assertIsNone(report_data.load_report_readiness()["source_validation_error_code"])
        self.assertEqual(self.query("SELECT * FROM published_snapshot"), published)
        self.cli("report-check")

    def test_pilot_cli_publication_and_rejection_paths(self):
        today = datetime.now(TZ).date()
        monday = (today - timedelta(days=today.weekday())).isoformat()
        publish = ("publish", "--week", monday, "--as-of-date", today.isoformat())
        check = self.cli("source-check")
        self.assertIn("objects=2 mail=2 tasks=4 blocks=2", check)
        self.assertEqual(self.query("SELECT count(*) FROM source_ingest_run"), [(0,)])
        self.cli("once")
        self.assertEqual(self.sheet_calls, 2)
        self.assertEqual(self.query("SELECT mail_id, number FROM mail_current ORDER BY mail_id"),
                         [("m1", "0007"), ("m2", "0007")])
        self.assertEqual(self.query("SELECT object_id FROM v_manager_object_current"), [("a",)])
        self.assertEqual(self.query("SELECT object_id FROM v_attention_current"), [("a",)])
        self.assertEqual(self.query("SELECT block_key FROM status_block_current ORDER BY position"), [("x2",), ("x1",)])
        self.cli(*publish)
        with patch.dict(os.environ, {"DASHBOARD_DB_USER": "dashboard_reader"}):
            conn = pipeline_db.db_connect()
        try:
            self.assertEqual(self.query(
                'SELECT task_id, mail_id, "Оценка срока", "В портфеле" FROM v_manager_task_by_week ORDER BY task_id',
                conn.cursor(),
            ), [("t1", "m1", "Просрочено", "Да"), ("t2", "m1", "Срок сегодня", "Да"),
                ("t3", None, "Без срока", "Нет"), ("t4", None, "План", "Да")])
            self.assert_display_contract(conn.cursor(), monday)
        finally:
            conn.close()
        self.cli("report-check")
        self.cli("report", "--sample")
        self.assertTrue((self.output / "pdf/sample-weekly-object-report.pdf").read_bytes().startswith(b"%PDF-"))
        self.smtp.assert_not_called()

        # Ignore physical order, localized display labels and formulas in calc_*.
        self.headers["Контроль"] = [*reversed(self.headers["Контроль"]), "calc_test"]
        formula = {"userEnteredValue": {"formulaValue": "=1"}, "effectiveValue": {"numberValue": 1}}
        self.rows["Контроль"] = [[*reversed(row), formula] for row in reversed(self.rows["Контроль"])]
        self.cli("once")
        self.cli(*publish)
        self.assertEqual(self.query("SELECT revision, source_format FROM weekly_snapshot"), [(1, "mtp-v2")])
        self.assert_rejection_gate(publish, formula)

        # Malformed inputs and unresolved business rules fail without changing current values.
        for table, row, col, bad, error in [
            ("Письма", 0, 3, formula, "mtp_formula_or_error"),
            ("Письма", 0, 4, "2026-12-16", "mtp_date_required"),
            ("Письма", 0, 6, "Уточнить", "mtp_reply_requirement_unknown"),
            ("Письма", 0, 10, "m2", "mtp_reply_cycle"),
            ("Письма", 1, 1, "b", "mtp_invalid_reply_link"),
        ]:
            with self.subTest(error=error):
                before = self.rows[table][row][col]
                self.rows[table][row][col] = bad
                self.assertIn(error, self.cli("source-check", expected=1))
                self.rows[table][row][col] = before
        with patch.dict(os.environ, {"SOURCE_FORMAT": "legacy"}):
            with self.assertLogs("dashboard_ingest", level="ERROR") as logs:
                self.cli("once", expected=1)
            self.assertIn("source_format_migration_required", logs.output[0])
        self.assertEqual(
            report_data.load_report_readiness()["source_validation_error_code"], "source_format_migration_required",
        )

        # Task-only changes create a genuine revision. The old one remains intact.
        index = self.headers["Контроль"].index("action")
        self.rows["Контроль"][2][index] = "Скорректировано"
        self.cli("once")
        self.cli(*publish)
        self.assertEqual(self.query("SELECT revision FROM weekly_snapshot ORDER BY revision"), [(1,), (2,)])
        self.assertEqual(self.query('SELECT "Поручение" FROM v_manager_task_by_week WHERE task_id = \'t2\''),
                         [("Скорректировано",)])
        self.cli("rollback", "--week", monday, "--revision", "1", "--reason", "Тест")
        self.assertEqual(self.query('SELECT "Поручение" FROM v_manager_task_by_week WHERE task_id = \'t2\''),
                         [("Ответить",)])

        self.rows["Контроль"].pop(0)
        with self.assertLogs("dashboard_ingest", level="WARNING") as logs:
            self.cli("once", expected=1)
        self.assertIn("tasks=1", logs.output[0])
        token = re.search("confirmation=([a-f0-9]{64})", logs.output[0]).group(1)
        self.assertEqual(self.query("SELECT count(*) FROM task_current"), [(4,)])
        self.cli("once", "--confirm-removals", token)
        self.assertEqual(self.query("SELECT count(*) FROM task_current"), [(3,)])
        self.assertEqual(self.query("SELECT count(*) FROM v_manager_task_by_week"), [(4,)])
