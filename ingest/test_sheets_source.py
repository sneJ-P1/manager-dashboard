import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from google.auth.exceptions import TransportError

from sheets_source import (
    IngestError,
    RangeSpec,
    SheetsReader,
    normalize_card,
    normalize_mail_records,
    pad_values,
    read_layout,
)


class SheetsSourceTests(unittest.TestCase):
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
        response.json.return_value = {
            "spreadsheetId": "book",
            "valueRanges": [{"range": "'Лист'!A1", "values": [["Объект"]]}],
        }
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        reader.session.get.side_effect = [TransportError("temporary network failure"), response]
        with patch("sheets_source.time.sleep"):
            spec = RangeSpec("card", "status", "book", "'Лист'!A1", 1, 1)
            self.assertEqual(reader.read_ranges([spec]), {"card": [["Объект"]]})
        self.assertEqual(reader.session.get.call_count, 2)

    def test_batch_groups_by_book_and_pads_omitted_values(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()

        def respond(url, *, params, timeout):
            self.assertTrue(url.endswith("/values:batchGet"))
            self.assertEqual(params["majorDimension"], "ROWS")
            self.assertEqual(params["valueRenderOption"], "FORMATTED_VALUE")
            response = Mock(ok=True, status_code=200)
            response.json.return_value = {
                "spreadsheetId": url.split("/")[-2],
                "valueRanges": [
                    {"range": r, "values": [[r]]} if r != "Sheet!B1" else {"range": r}
                    for r in params["ranges"]
                ],
            }
            return response

        reader.session.get.side_effect = respond
        specs = [
            RangeSpec("a", "status", "book1", "Sheet!A1", 1, 1),
            RangeSpec("b", "mail", "book2", "Sheet!B1", 1, 1),
            RangeSpec("c", "status", "book1", "Sheet!C1", 1, 1),
        ]
        expected = {"a": [["Sheet!A1"]], "b": [[""]], "c": [["Sheet!C1"]]}
        self.assertEqual(reader.read_ranges(specs), expected)
        self.assertEqual(reader.session.get.call_count, 2)
        reader.session.get.reset_mock()
        with patch("sheets_source.RANGE_QUERY_BUDGET", 20):
            self.assertEqual(reader.read_ranges(specs), expected)
        self.assertEqual(reader.session.get.call_count, 3)

    def test_invalid_or_partial_batch_is_rejected(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        response = reader.session.get.return_value
        spec = RangeSpec("a", "status", "book", "Sheet!A1", 1, 1)
        for book, entries in [
            ("wrong", [{"range": "Sheet!A1"}]),
            ("book", []),
            ("book", [{}, {}]),
            ("book", [{"range": "Sheet!A1", "majorDimension": "COLUMNS"}]),
            ("book", [{"range": "Sheet!A1", "values": [["ok"], ["extra"]]}]),
            ("book", [{"range": "Sheet!A1", "values": "invalid"}]),
        ]:
            with self.subTest(entries=entries, book=book), self.assertRaises(IngestError):
                response.json.return_value = {"spreadsheetId": book, "valueRanges": entries}
                reader.read_ranges([spec])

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
