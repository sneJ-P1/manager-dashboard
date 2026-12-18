"""Read the opt-in MTP v2 workbook via the existing read-only Sheets session."""
from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import quote, urlsplit

import requests
from google.auth.exceptions import TransportError

from sheets_source import IngestError, RangeSpec, canonical_hash, required


VERSION = "mtp-2.0"
FIELDS = {
    "Объекты": "object_id title owner as_of_date topic_status short_status decision? stage risk? active basis? description?",
    "Письма": "mail_id object_id direction number mail_date content reply_required sender recipient section reply_to_id? status_comment? url?",
    "Контроль": "task_id object_id action owner due_on? state task_kind mail_id? started_on? closed_on? note?",
    "Блоки": "block_id object_id block_kind heading body sort_order? url?",
}
FIXED = {
    "topic_status": {"В работе", "Нужно решение", "На паузе", "Завершено"},
    "direction": {"вх", "исх"},
    "section": {"Основные письма", "Текущая переписка"},
    "reply_required": {"Да", "Нет", "Уточнить"},
    "task_kind": {"Обязательство", "План"},
    "state": {"Открыто", "Выполнено", "Снято"},
    "active": {"Да", "Нет"},
}
DICTIONARIES = (*FIXED, "stage", "block_kind")
DATES = {"as_of_date", "mail_date", "due_on", "started_on", "closed_on"}
RANGES = {
    "status.mtp_version": ("Начало", "'Начало'!B2"),
    "status.mtp_objects": ("Объекты", "'Объекты'"),
    "mail.mtp_letters": ("Письма", "'Письма'"),
    "status.mtp_tasks": ("Контроль", "'Контроль'"),
    "status.mtp_blocks": ("Блоки", "'Блоки'"),
    "status.mtp_lists": ("Справочники", "'Справочники'"),
}
GRID_FIELDS = (
    "spreadsheetId,sheets(properties(title),data(startRow,startColumn,"
    "rowData(values(userEnteredValue,effectiveValue,effectiveFormat(numberFormat(type))))))"
)
SHEETS_EPOCH = date(1899, 12, 30)
ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
EXTENSION = re.compile(r"(?:x|calc)_[a-z][a-z0-9_]*")


def range_specs() -> list[RangeSpec]:
    book = required("MTP_SPREADSHEET_ID")
    return [RangeSpec(key, "mail_register" if key.startswith("mail.") else "status", book, a1, 0, 0)
            for key, (_, a1) in RANGES.items()]


def require(condition: bool, code: str) -> None:
    if not condition:
        raise IngestError(f"mtp_{code}")


def _cell(cell: dict, key: str = ""):
    entered = cell.get("userEnteredValue") or {}
    effective = cell.get("effectiveValue") or {}
    require("formulaValue" not in entered and "errorValue" not in effective, "formula_or_error")
    # Reject calculated spills/data sources even if no formula is entered in this cell.
    require(entered == effective, "derived_value")
    if not entered:
        return None
    if "stringValue" in entered:
        return entered["stringValue"].strip() or None
    if "numberValue" in entered:
        number = entered["numberValue"]
        if key in DATES:
            fmt = cell.get("effectiveFormat", {}).get("numberFormat", {}).get("type")
            require(fmt == "DATE" and number % 1 == 0, "date_required")
            require(2 <= number <= (date(2100, 12, 31) - SHEETS_EPOCH).days, "date_out_of_range")
            return SHEETS_EPOCH + timedelta(days=int(number))
        return int(number) if number % 1 == 0 else number
    if "boolValue" in entered:
        return entered["boolValue"]
    raise IngestError("mtp_invalid_cell")


def _rows(grids: dict, sheet: str, keys: set[str]):
    values = grids[sheet]
    require(bool(values), "missing_headers")
    headers = [_cell(cell) for cell in values[0]]
    while headers and headers[-1] is None:
        headers.pop()
    require(all(type(key) is str for key in headers) and len(headers) == len(set(headers)), "invalid_headers")
    require(keys <= set(headers), "missing_headers")
    require(all(EXTENSION.fullmatch(k) for k in set(headers) - keys), "unknown_header")

    # Captions are not field keys, but a missing header row can otherwise
    # silently discard the first record when somebody pastes from row 2.
    captions = values[1] if len(values) > 1 else []
    try:
        valid_captions = isinstance(captions, list) and all(
            i < len(captions) and isinstance(_cell(captions[i]), str)
            for i, key in enumerate(headers) if key in keys
        )
    except (IngestError, AttributeError, TypeError, ValueError):
        valid_captions = False
    if not valid_captions:
        exc = IngestError("mtp_invalid_caption")
        exc.location = f"{sheet}:2"
        raise exc

    for number, cells in enumerate(values[2:], 3):
        try:
            require(not any(_cell(cell) is not None for cell in cells[len(headers):]), "unkeyed_cell")
            row = {
                name: _cell(cells[i], name) if i < len(cells) else None
                for i, name in enumerate(headers) if not name.startswith("calc_")
            }
            if any(value is not None for value in row.values()):
                yield number, {key: value for key, value in row.items() if key in keys}
        except IngestError as exc:
            # Diagnostic coordinates only, never spreadsheet values.
            exc.location = f"{sheet}:{number}"
            raise


def _dictionaries(grids: dict) -> dict[str, set[str]]:
    result = {key: set() for key in DICTIONARIES}
    for _, row in _rows(grids, "Справочники", set(result)):
        for key, value in row.items():
            if value is not None:
                require(type(value) is str and value not in result[key], "invalid_dictionary")
                result[key].add(value)
    require(all(result.values()) and all(result[key] == expected for key, expected in FIXED.items()),
            "invalid_dictionary")
    return result


def _validate_url(value: str) -> None:
    try:
        link = urlsplit(value)
        valid = link.scheme == "https" and link.hostname and link.username is None
        valid = valid and not any(c.isspace() or ord(c) < 32 for c in value) and "\\" not in value
    except ValueError:
        valid = False
    require(bool(valid), "invalid_url")


def _tables(grids: dict, lists: dict[str, set[str]]) -> dict[str, dict[str, dict]]:
    tables = {}
    for name, spec in FIELDS.items():
        fields = spec.split()
        primary = fields[0]
        required_keys = {key for key in fields if not key.endswith("?")}
        keys = {key.rstrip("?") for key in fields}
        table = tables[name] = {}
        for number, row in _rows(grids, name, keys):
            try:
                for key, value in row.items():
                    if value is None:
                        require(key not in required_keys, f"required_{key}")
                    elif key in DATES:
                        require(type(value) is date, "date_required")
                    elif key == "sort_order":
                        require(type(value) is int and 1 <= value <= 99999, "invalid_sort_order")
                    else:
                        require(type(value) is str, f"text_required_{key}")
                        if key in lists:
                            require(value in lists[key], f"invalid_{key}")
                        elif key.endswith("_id"):
                            require(bool(ID_PATTERN.fullmatch(value)), f"invalid_{key}")
                        elif key == "url":
                            _validate_url(value)
                require(row[primary] not in table, f"duplicate_{primary}")
                table[row[primary]] = row
            except IngestError as exc:
                exc.location = f"{name}:{number}"
                raise
    _validate_links(tables)
    return tables


def _validate_links(tables: dict) -> None:
    objects, mail, tasks, blocks = (tables[key] for key in FIELDS)
    require(bool(objects), "no_objects")
    for obj in objects.values():
        require(obj["topic_status"] != "Нужно решение" or bool(obj["decision"]), "decision_required")
    for table in (mail, tasks, blocks):
        require(all(row["object_id"] in objects for row in table.values()), "unknown_object")
    obligations = set()
    for task in tasks.values():
        letter_id = task["mail_id"]
        if letter_id is not None:
            require(letter_id in mail and mail[letter_id]["object_id"] == task["object_id"], "invalid_task_mail_link")
            if task["task_kind"] == "Обязательство":
                obligations.add(letter_id)
        started, due, closed = (task[key] for key in ("started_on", "due_on", "closed_on"))
        as_of = objects[task["object_id"]]["as_of_date"]
        require((task["state"] == "Открыто") == (closed is None), "invalid_task_state")
        require(task["state"] != "Снято" or bool(task["note"]), "withdrawal_note_required")
        require(not closed or closed <= as_of, "task_closed_after_as_of")
        require(not started or (not closed or started <= closed) and (not due or started <= due), "invalid_task_dates")
    predecessors = {}
    for key, letter in mail.items():
        require(letter["reply_required"] != "Уточнить", "reply_requirement_unknown")
        require(letter["reply_required"] != "Да" or key in obligations, "missing_reply_obligation")
        previous = letter["reply_to_id"]
        if previous is not None:
            require(previous in mail and mail[previous]["object_id"] == letter["object_id"], "invalid_reply_link")
            predecessors[key] = previous
    # Visit a reply chain only once, including when many letters share ancestors.
    visited = set()
    for letter_id in predecessors:
        seen = set()
        while letter_id in predecessors and letter_id not in visited:
            require(letter_id not in seen, "reply_cycle")
            seen.add(letter_id)
            letter_id = predecessors[letter_id]
        visited.update(seen)


def _plain(row: dict) -> dict:
    return {key: value.isoformat() if isinstance(value, date) else value for key, value in row.items()}


def _normalize(tables: dict) -> tuple[list[dict], list[dict], list[dict]]:
    objects, mail, tasks, blocks = (tables[key] for key in FIELDS)
    by_object: dict[str, list[dict]] = {key: [] for key in objects}
    for block in blocks.values():
        by_object[block["object_id"]].append(block)
    object_items = []
    for key, obj in sorted(objects.items()):
        entries = sorted(by_object[key], key=lambda b: (b["sort_order"] or 100000, b["block_id"]))
        raw = _plain(obj)
        object_items.append({
            **{name: obj[name] for name in (
                "object_id", "title", "as_of_date", "topic_status", "short_status", "basis", "description"
            )},
            "source_key": "status", "source_sheet": "Объекты",
            "source_hash": canonical_hash([raw, entries]),
            "source_attributes": {name: obj[name] for name in ("owner", "decision", "stage", "risk", "active")},
            "raw_rows": raw,
            "blocks": [
                {"block_key": block["block_id"], "label": block["heading"], "value": block["body"],
                 "position": position, "raw_row": block,
                 "source_attributes": {name: block[name] for name in ("block_kind", "sort_order", "url")}}
                for position, block in enumerate(entries, 1)
            ],
        })
    mail_items = [
        {
            **{name: letter[name] for name in (
                "mail_id", "object_id", "direction", "number", "mail_date", "sender", "recipient",
                "content", "status_comment",
            )},
            "control_deadline": None, "source_section": letter["section"], "position": position,
            "source_attributes": {name: letter[name] for name in ("reply_required", "reply_to_id", "url")},
        }
        for position, (_, letter) in enumerate(sorted(mail.items()), 1)
    ]
    return object_items, mail_items, [task for _, task in sorted(tasks.items())]


def read_source(reader, specs: list[RangeSpec]) -> tuple:
    book = specs[0].spreadsheet_id
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(book, safe='')}"
    try:
        response = reader._get(url, {"ranges": [spec.range_a1 for spec in specs], "fields": GRID_FIELDS})
    except (requests.RequestException, TransportError) as exc:
        raise IngestError("google_network_error") from exc
    if not response.ok:
        raise IngestError(f"google_http_{response.status_code}")
    try:
        body = response.json()
        require(body["spreadsheetId"] == book, "response_book_mismatch")
        grids = {}
        expected = {name for name, _ in RANGES.values()}
        for sheet in body["sheets"]:
            name = sheet["properties"]["title"]
            require(name in expected and name not in grids, "invalid_sheet")
            grid, = sheet["data"]
            offset = 1 if name == "Начало" else 0
            require(grid.get("startRow", 0) == offset and grid.get("startColumn", 0) == offset, "invalid_grid_offset")
            grids[name] = [row.get("values", []) for row in grid.get("rowData", [])]
        require(set(grids) == expected, "missing_sheet")
        require(_cell(grids["Начало"][0][0]) == VERSION, "invalid_version")
        lists = _dictionaries(grids)
        tables = _tables(grids, lists)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise IngestError("mtp_invalid_grid_response") from exc
    objects, mail, tasks = _normalize(tables)
    # Canonical field/ID order. Cosmetic worksheet edits do not mark sources changed.
    values = {
        key: [_plain(row) for _, row in sorted(tables[name].items())] if name in tables
        else {field: sorted(options) for field, options in lists.items()}
        if name == "Справочники" else VERSION
        for key, (name, _) in RANGES.items()
    }
    modified = reader.modified_at(book)
    return values, objects, mail, tasks, {"status": modified, "mail_register": modified}
