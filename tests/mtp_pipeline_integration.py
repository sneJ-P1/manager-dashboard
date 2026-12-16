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

import app
import mtp_source
import pipeline_db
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
            "DASHBOARD_DB_PASSWORD": "test",
            "GOOGLE_SERVICE_ACCOUNT_FILE": str(root / "fake.json"),
            "REPORT_OUTPUT_DIR": str(self.output),
            "SOURCE_FORMAT": "mtp-v2",
            "MTP_SPREADSHEET_ID": "pilot",
        }, clear=True))
        self.now = date(2026, 12, 16)
        due = self.now - timedelta(days=1)
        self.rows = {
            "Объекты": [
                ["a", "Первый", "Владелец", self.now, "Нужно решение", "Описание", "Выбрать вариант",
                 "Подготовка", "Риск", "Да", None, None],
                ["b", "Архив", "Владелец", self.now, "Нужно решение", "Описание", "Старый вопрос",
                 "Подготовка", None, "Нет", None, None],
            ],
            "Письма": [
                ["m1", "a", "вх", "0007", self.now, "Входящее", "Да", "От", "Кому",
                 "Основные письма", None, None, "https://example.org/a"],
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
                ["x1", "a", "Другое", "Одинаковый заголовок", "Содержимое", 3, "https://example.org/block"],
                ["x2", "a", "Другое", "Одинаковый заголовок", "Другой текст", 1, None],
            ],
        }
        lists = {**mtp_source.FIXED, "stage": {"Подготовка"}, "block_kind": {"Другое"}}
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
                values = [head, ["Подписи"], *self.rows[name]]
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
