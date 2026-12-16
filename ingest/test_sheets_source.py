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

    @staticmethod
    def grid(*rows, row=0, column=0):
        return {
            **({"startRow": row} if row else {}),
            **({"startColumn": column} if column else {}),
            **({"rowData": [{"values": values} for values in rows]} if rows else {}),
        }

    @staticmethod
    def sheet(title, *grids):
        return {"properties": {"title": title}, "data": list(grids)}

    def test_google_auth_transport_failure_is_retried(self):
        response = Mock(ok=True)
        response.json.return_value = {
            "spreadsheetId": "book",
            "sheets": [self.sheet("Лист", self.grid([{"formattedValue": "Объект"}]))],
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
            self.assertTrue(url.startswith("https://sheets.googleapis.com/v4/spreadsheets/"))
            self.assertIn("formattedValue", params["fields"])
            self.assertIn("effectiveValue(errorValue)", params["fields"])
            response = Mock(ok=True, status_code=200)
            grids = {
                "Sheet!A1:B2": self.grid([{"formattedValue": "ok"}]),
                "Sheet!B1": self.grid(column=1),
                "Sheet!C1": self.grid([{"formattedValue": "other"}], column=2),
            }
            response.json.return_value = {
                "spreadsheetId": url.rsplit("/", 1)[-1],
                # GridData order isn't the source identity.
                "sheets": [self.sheet("Sheet", *[grids[r] for r in reversed(params["ranges"])])],
            }
            return response

        reader.session.get.side_effect = respond
        specs = [
            RangeSpec("a", "status", "book1", "Sheet!A1:B2", 2, 2),
            RangeSpec("b", "mail", "book2", "Sheet!B1", 1, 1),
            RangeSpec("c", "status", "book1", "Sheet!C1", 1, 1),
        ]
        expected = {"a": [["ok", ""], ["", ""]], "b": [[""]], "c": [["other"]]}
        self.assertEqual(reader.read_ranges(specs), expected)
        self.assertEqual(reader.session.get.call_count, 2)
        reader.session.get.reset_mock()
        with patch("sheets_source.RANGE_QUERY_BUDGET", 20):
            self.assertEqual(reader.read_ranges(specs), expected)
        self.assertEqual(reader.session.get.call_count, 3)

    def test_exact_origins_with_quotes_apostrophe_exclamation_and_single_cells(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        requested = "'Сводка O''Brien ! 2026'!AA12"
        response = reader.session.get.return_value
        response.json.return_value = {
            "spreadsheetId": "book",
            "sheets": [self.sheet("Сводка O'Brien ! 2026", self.grid([{"formattedValue": "0017"}], row=11, column=26))],
        }
        for a1 in (requested, requested + ":AA12"):
            with self.subTest(a1=a1):
                spec = RangeSpec("one", "status", "book", a1, 1, 1)
                self.assertEqual(reader.read_ranges([spec]), {"one": [["0017"]]})

    def test_invalid_or_partial_batch_is_rejected(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        response = reader.session.get.return_value
        spec = RangeSpec("a", "status", "book", "Sheet!A1", 1, 1)
        sheet = self.sheet("Sheet", self.grid())
        for book, sheets, error in [
            ("wrong", [sheet], "google_invalid_response"),
            ("book", [], "google_invalid_response"),
            ("book", [self.sheet("Wrong sheet", self.grid())], "google_invalid_response"),
            ("book", [self.sheet("sheet", self.grid())], "google_invalid_response"),
            ("book", [self.sheet("Sheet", self.grid(row=1))], "google_invalid_response"),
            ("book", [self.sheet("Sheet", self.grid(column=1))], "google_invalid_response"),
            ("book", [self.sheet("Sheet", {"startRow": False})], "google_invalid_response"),
            ("book", [self.sheet("Sheet", self.grid(), self.grid())], "google_invalid_response"),
            ("book", [sheet, sheet], "google_invalid_response"),
            ("book", [self.sheet("Sheet")], "google_invalid_response"),
            ("book", [self.sheet("Sheet", self.grid([], []))], "google_response_out_of_range"),
            ("book", [self.sheet("Sheet", self.grid([{}, {}]))], "google_response_out_of_range"),
            ("book", [self.sheet("Sheet", {"rowData": "bad"})], "google_invalid_values"),
            ("book", [self.sheet("Sheet", self.grid(["bad cell"]))], "google_invalid_row"),
            ("book", [self.sheet("Sheet", self.grid([{"formattedValue": 123}]))], "google_invalid_row"),
        ]:
            with self.subTest(sheets=sheets, book=book), self.assertRaisesRegex(IngestError, error):
                response.json.return_value = {"spreadsheetId": book, "sheets": sheets}
                reader.read_ranges([spec])

    def test_another_valid_range_does_not_cover_a_missing_range(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        reader.session.get.return_value.json.return_value = {
            "spreadsheetId": "book",
            "sheets": [self.sheet("Sheet", self.grid([{"formattedValue": "yes"}]))],
        }
        specs = [
            RangeSpec("first", "status", "book", "Sheet!A1", 1, 1),
            RangeSpec("missing", "status", "book", "Sheet!A3", 1, 1),
        ]
        with self.assertRaisesRegex(IngestError, "google_invalid_response"):
            reader.read_ranges(specs)

    def test_typed_cell_error_is_rejected_without_rejecting_same_literal_text(self):
        reader = SheetsReader.__new__(SheetsReader)
        reader.session = Mock()
        response = reader.session.get.return_value
        spec = RangeSpec("date", "status", "book", "Sheet!B2:D2", 1, 3)
        for error_display in ("#N/A", "#REF!"):
            cells = [
                {"formattedValue": "05.12.2026", "effectiveValue": {}},
                {"formattedValue": error_display},
                {"formattedValue": "0017"},
            ]
            response.json.return_value = {
                "spreadsheetId": "book", "sheets": [self.sheet("Sheet", self.grid(cells, row=1, column=1))],
            }
            self.assertEqual(reader.read_ranges([spec]), {"date": [["05.12.2026", error_display, "0017"]]})
            cells[1]["effectiveValue"] = {"errorValue": {"type": "N_A", "message": "Do not leak this value"}}
            with self.assertRaisesRegex(IngestError, "^google_cell_error$"):
                reader.read_ranges([spec])

    def test_partial_mail_section_is_rejected(self):
        sections = [{"key": "main", "label": "Основные", "first_row": 5, "minimum_rows": 1}]
        objects = [{"object_id": "one", "title": "Первый"}]
        with self.assertRaisesRegex(IngestError, "mail_section_incomplete"):
            normalize_mail_records({"mail.main": [[""] * 9]}, objects, sections)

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
