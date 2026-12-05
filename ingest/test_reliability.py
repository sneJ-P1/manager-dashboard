import json
import os
import tempfile
import unittest
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from google.auth.exceptions import TransportError

from app import IngestError, RangeSpec, SheetsReader, normalize_card, normalize_mail_records, pad_values, read_layout
from report import ReportError, _reserve_delivery


class ReliabilityTests(unittest.TestCase):
    def test_overlapping_source_ranges_are_rejected(self):
        layout = json.loads(Path(__file__).with_name("source-layout.json").read_text(encoding="utf-8"))
        layout["mail"]["sections"][1]["first_row"] = layout["mail"]["sections"][0]["last_row"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "layout.json"
            path.write_text(json.dumps(layout), encoding="utf-8")
            with patch.dict(os.environ, {"SOURCE_LAYOUT_FILE": str(path)}):
                with self.assertRaisesRegex(IngestError, "source_layout_invalid"):
                    read_layout()

    def test_google_auth_transport_failure_is_retried(self):
        response = Mock(ok=True)
        response.json.return_value = {"values": [["Объект"]]}
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        reader.session.get.side_effect = [TransportError("temporary network failure"), response]
        with patch("app.time.sleep"):
            self.assertEqual(reader.read(RangeSpec("card", "status", "book", "'Лист'!A1", 1, 1)), [["Объект"]])
        self.assertEqual(reader.session.get.call_count, 2)

    def test_partial_mail_section_is_rejected(self):
        sections = [{"key": "main", "label": "Основные", "first_row": 5, "minimum_rows": 1}]
        objects = [{"object_id": "one", "title": "Первый"}]
        with self.assertRaisesRegex(IngestError, "mail_section_incomplete"):
            normalize_mail_records({"mail.main": pad_values([], 1, 9)}, objects, sections)

    def test_letter_id_survives_section_move(self):
        objects = [{"object_id": "one", "title": "Первый"}]
        letter = ["вх", "№7", "05.12.2026", "А", "Б", "Письмо", "", "", "Первый"]
        sections = [
            {"key": "main", "label": "Основные", "first_row": 5, "minimum_rows": 0},
            {"key": "current", "label": "Текущие", "first_row": 13, "minimum_rows": 0},
        ]
        before, = normalize_mail_records({"mail.main": [letter], "mail.current": []}, objects, sections)
        after, = normalize_mail_records({"mail.main": [], "mail.current": [letter]}, objects, sections)
        self.assertEqual(before["mail_id"], after["mail_id"])

    def test_block_id_survives_row_reordering(self):
        rows = [[label, ""] for label in ("Первый", "Дата", "Сводка", "Статус", "Контакты", "Основание", "Описание")]
        first = ["Мероприятия", "Согласование"]
        second = ["Примечание", "Комментарий"]
        left = normalize_card("one", "Лист", [*rows, first, second])["blocks"]
        right = normalize_card("one", "Лист", [*rows, second, first])["blocks"]
        self.assertEqual(left[-2]["block_key"], right[-1]["block_key"])

    def test_duplicate_delivery_cannot_reserve_same_revision(self):
        data = SimpleNamespace(report_week=date(2026, 12, 7), revision=2)
        message = EmailMessage()
        message["To"] = "recipient@example.org"
        message["Message-ID"] = "<verification@example.org>"
        with tempfile.TemporaryDirectory() as directory:
            path = _reserve_delivery(Path(directory), data, message, "first")
            self.assertTrue(path.is_file())
            with self.assertRaisesRegex(ReportError, "smtp_delivery_already_reserved"):
                _reserve_delivery(Path(directory), data, message, "repeat")
            data.revision = 3
            self.assertNotEqual(path, _reserve_delivery(Path(directory), data, message, "new"))


if __name__ == "__main__":
    unittest.main()
