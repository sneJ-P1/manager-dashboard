import unittest
from datetime import date

from mtp_source import SHEETS_EPOCH, IngestError, _rows


def literal(value):
    if value is None:
        return {}
    if isinstance(value, date):
        atom = {"numberValue": (value - SHEETS_EPOCH).days}
        return {
            "userEnteredValue": atom,
            "effectiveValue": atom,
            "effectiveFormat": {"numberFormat": {"type": "DATE"}},
        }
    kind = {str: "stringValue", int: "numberValue", bool: "boolValue"}[type(value)]
    atom = {kind: value}
    return {"userEnteredValue": atom, "effectiveValue": atom}


class MtpCaptionTests(unittest.TestCase):
    def records(self, grid, *, sheet="Контроль"):
        return list(_rows({sheet: grid}, sheet, {"task_id", "due_on"}))

    def test_caption_text_can_change_and_follow_column_reorder(self):
        deadline = date(2026, 12, 14)
        for keys, captions, record in [
            (["task_id", "due_on"], ["Идентификатор", "Новый срок"], ["t-001", deadline]),
            (["due_on", "calc_check", "task_id", "x_details"], ["Срок", None, "Код"],
             [deadline, None, "t-001", "Примечание"]),
        ]:
            with self.subTest(keys=keys):
                grid = [[literal(v) for v in row] for row in (keys, captions, record)]
                self.assertEqual(self.records(grid), [(3, {"task_id": "t-001", "due_on": deadline})])

    def test_absent_or_nonliteral_canonical_caption_is_rejected(self):
        formula = {
            "userEnteredValue": {"formulaValue": '="Срок"'},
            "effectiveValue": {"stringValue": "Срок"},
        }
        for tail in [
            [],  # Entire caption row omitted.
            [[]],
            [[literal("Код")]],  # Canonical optional field still needs a caption.
            [[literal("Код"), literal("  ")]],
            [[literal("t-001"), literal(date(2026, 12, 14))]],  # Record pasted into row 2.
            [[literal("Код"), literal(True)]],
            [[literal("Код"), formula]],
        ]:
            with self.subTest(tail=tail):
                with self.assertRaises(IngestError) as err:
                    self.records([[literal("task_id"), literal("due_on")], *tail])
                self.assertEqual(err.exception.code, "mtp_invalid_caption")
                self.assertEqual(err.exception.location, "Контроль:2")

    def test_dictionary_also_requires_literal_captions(self):
        with self.assertRaises(IngestError) as err:
            list(_rows({"Справочники": [[literal("stage")], [{}]]}, "Справочники", {"stage"}))
        self.assertEqual(err.exception.code, "mtp_invalid_caption")
        self.assertEqual(err.exception.location, "Справочники:2")


if __name__ == "__main__":
    unittest.main()
