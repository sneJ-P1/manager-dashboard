from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import requests
from google.auth.exceptions import TransportError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account


LOG = logging.getLogger("dashboard_ingest")
GOOGLE_TIMEOUT = (12, 25)
# Keep space for the endpoint and fixed options under an 8 KiB request-line budget.
RANGE_QUERY_BUDGET = 6000
GRID_FIELDS = (
    "spreadsheetId,sheets(properties(title),"
    "data(startRow,startColumn,rowData(values(formattedValue,effectiveValue(errorValue)))))"
)
GOOGLE_RETRY_STATUSES = {429, 500, 502, 503, 504}
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
]
EXPECTED_MAIL_HEADERS = [
    "вх/исх",
    "№",
    "дата",
    "отправитель/подписант",
    "адресат/кому",
    "содержание",
    "контрольный срок (при наличии)",
    "статус/комментарий",
    "объект",
]


class IngestError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RangeSpec:
    key: str
    source_key: str
    spreadsheet_id: str
    range_a1: str
    rows: int
    columns: int


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing_config_{name.lower()}")
    return value


def mail_object_links(layout: dict[str, Any]) -> dict[tuple[str, str, str], str] | None:
    mail = layout["mail"]
    if "object_links" not in mail:
        return None
    entries = mail["object_links"]
    if not isinstance(entries, list):
        raise IngestError("source_layout_invalid")
    sections = {section["key"] for section in mail["sections"]}
    object_ids = {item["id"] for item in layout["objects"]}
    links = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"section", "direction", "number", "object_id"}:
            raise IngestError("source_layout_invalid")
        if not all(isinstance(value, str) for value in entry.values()):
            raise IngestError("source_layout_invalid")
        section = entry["section"]
        direction = entry["direction"].strip().casefold()
        number = entry["number"].strip().casefold()
        object_id = entry["object_id"]
        key = (section, direction, number)
        if section not in sections or direction not in {"вх", "исх"} or not number or object_id not in object_ids or key in links:
            raise IngestError("source_layout_invalid")
        links[key] = object_id
    return links


def read_layout() -> dict[str, Any]:
    path = Path(os.environ.get("SOURCE_LAYOUT_FILE", Path(__file__).with_name("source-layout.json")))
    try:
        layout = json.loads(path.read_text(encoding="utf-8"))
        objects = layout["objects"]
        mail = layout["mail"]
        sections = mail["sections"]
        if not isinstance(objects, list) or not objects or not isinstance(sections, list) or not sections:
            raise ValueError
        if not all(
            re.fullmatch(r"[a-z0-9][a-z0-9_-]*", item["id"])
            and item["sheet"].strip()
            and type(item["last_row"]) is int
            and type(item["minimum_blocks"]) is int
            and 7 <= item["minimum_blocks"] <= item["last_row"]
            for item in objects
        ):
            raise ValueError
        if len({item["id"] for item in objects}) != len(objects) or len({item["sheet"] for item in objects}) != len(objects):
            raise ValueError
        header_rows = [mail["header_row"]]
        if "object_links" not in mail or "current_object_header_row" in mail:
            header_rows.append(mail["current_object_header_row"])
        if not mail["sheet"].strip() or not all(type(row) is int and row > 0 for row in header_rows):
            raise ValueError
        if not all(
            part["key"] not in {"headers", "current_header"}
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", part["key"])
            and part["label"].strip()
            and all(type(part[key]) is int for key in ("first_row", "last_row", "minimum_rows"))
            and 0 < part["first_row"] <= part["last_row"]
            and 0 <= part["minimum_rows"] <= part["last_row"] - part["first_row"] + 1
            for part in sections
        ):
            raise ValueError
        if len({part["key"] for part in sections}) != len(sections) or len({part["label"] for part in sections}) != len(sections):
            raise ValueError
        spans = sorted([(row, row) for row in header_rows] + [(part["first_row"], part["last_row"]) for part in sections])
        if any(left[1] >= right[0] for left, right in zip(spans, spans[1:])):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise IngestError("source_layout_invalid") from exc
    mail_object_links(layout)
    return layout


def range_specs(layout: dict[str, Any]) -> list[RangeSpec]:
    status_id = required("STATUS_SPREADSHEET_ID")
    mail_id = required("MAIL_REGISTER_SPREADSHEET_ID")
    def quoted_sheet(name: str) -> str:
        return "'" + name.replace("'", "''") + "'"

    mail = layout["mail"]
    sheet = quoted_sheet(mail["sheet"])
    header = mail["header_row"]
    legacy_title_column = "object_links" not in mail
    last_column, columns = ("I", 9) if legacy_title_column else ("H", 8)
    return [
        *(
            RangeSpec(f"status.{item['id']}", "status", status_id,
                      f"{quoted_sheet(item['sheet'])}!A1:B{item['last_row']}", item["last_row"], 2)
            for item in layout["objects"]
        ),
        RangeSpec("mail.headers", "mail_register", mail_id, f"{sheet}!A{header}:{last_column}{header}", 1, columns),
        *(
            [RangeSpec("mail.current_header", "mail_register", mail_id,
                       f"{sheet}!I{mail['current_object_header_row']}", 1, 1)]
            if legacy_title_column else []
        ),
        *(
            RangeSpec(f"mail.{part['key']}", "mail_register", mail_id,
                      f"{sheet}!A{part['first_row']}:{last_column}{part['last_row']}",
                      part["last_row"] - part["first_row"] + 1, columns)
            for part in mail["sections"]
        ),
    ]


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _range_origin(spec: RangeSpec) -> tuple[str, int, int]:
    """Decode a bounded A1 range generated by range_specs, not a named range."""
    title, separator, cells = spec.range_a1.rpartition("!")
    match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)(?::([A-Z]+)([1-9][0-9]*))?", cells)
    if not separator or not title or not match:
        raise IngestError("source_layout_invalid")
    if title.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')+'", title):
            raise IngestError("source_layout_invalid")
        title = title[1:-1].replace("''", "'")

    def column_index(letters: str) -> int:
        result = 0
        for letter in letters:
            result = 26 * result + ord(letter) - ord("A") + 1
        return result - 1

    first_col, first_row, last_col, last_row = match.groups()
    row, col = int(first_row) - 1, column_index(first_col)
    if (int(last_row or first_row) - row != spec.rows
            or column_index(last_col or first_col) - col + 1 != spec.columns):
        raise IngestError("source_layout_invalid")
    return title, row, col


def _formatted_grid_values(grid: dict[str, Any], spec: RangeSpec) -> list[list[str]]:
    rows = grid.get("rowData", [])
    if not isinstance(rows, list):
        raise IngestError("google_invalid_values")
    if len(rows) > spec.rows:
        raise IngestError("google_response_out_of_range")
    result = []
    for row in rows:
        cells = row.get("values", []) if isinstance(row, dict) else None
        if not isinstance(cells, list):
            raise IngestError("google_invalid_row")
        if len(cells) > spec.columns:
            raise IngestError("google_response_out_of_range")
        values = []
        for cell in cells:
            if not isinstance(cell, dict):
                raise IngestError("google_invalid_row")
            effective = cell.get("effectiveValue", {})
            if not isinstance(effective, dict):
                raise IngestError("google_invalid_row")
            if "errorValue" in effective:
                raise IngestError("google_cell_error")
            display = cell.get("formattedValue", "")
            if not isinstance(display, str):
                raise IngestError("google_invalid_row")
            values.append(display)
        result.append(values + [""] * (spec.columns - len(values)))
    result.extend([""] * spec.columns for _ in range(spec.rows - len(result)))
    return result


@lru_cache(maxsize=1)
def google_session(key_file: Path, _file_version: tuple[int, int]) -> AuthorizedSession:
    credentials = service_account.Credentials.from_service_account_file(str(key_file), scopes=GOOGLE_SCOPES)
    return AuthorizedSession(credentials)


class SheetsReader:
    def __init__(self) -> None:
        key_file = Path(required("GOOGLE_SERVICE_ACCOUNT_FILE"))
        if not key_file.is_file():
            raise RuntimeError("missing_service_account_file")
        stat = key_file.stat()
        self.session = google_session(key_file, (stat.st_ino, stat.st_mtime_ns))

    def _get(self, url: str, params: dict[str, str | list[str]]) -> requests.Response:
        for delay in (1, 2):
            try:
                response = self.session.get(url, params=params, timeout=GOOGLE_TIMEOUT)
            except (requests.RequestException, TransportError):
                pass
            else:
                if response.status_code not in GOOGLE_RETRY_STATUSES:
                    return response
            time.sleep(delay)
        return self.session.get(url, params=params, timeout=GOOGLE_TIMEOUT)

    def read_ranges(self, specs: list[RangeSpec]) -> dict[str, list[list[str]]]:
        by_book: dict[str, list[RangeSpec]] = {}
        for spec in specs:
            by_book.setdefault(spec.spreadsheet_id, []).append(spec)

        values = {}
        for book, book_specs in by_book.items():
            batch: list[RangeSpec] = []
            size = 0
            for spec in book_specs:
                length = len(urlencode({"ranges": spec.range_a1})) + 1
                if batch and size + length > RANGE_QUERY_BUDGET:
                    values.update(self._read_batch(book, batch))
                    batch, size = [], 0
                batch.append(spec)
                size += length
            values.update(self._read_batch(book, batch))
        return values

    def _read_batch(self, book: str, specs: list[RangeSpec]) -> dict[str, list[list[str]]]:
        expected = {_range_origin(spec): spec for spec in specs}
        if len(expected) != len(specs):
            raise IngestError("source_layout_invalid")
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(book, safe='')}"
        params = {"ranges": [spec.range_a1 for spec in specs], "fields": GRID_FIELDS}
        try:
            response = self._get(url, params)
        except (requests.RequestException, TransportError) as exc:
            raise IngestError("google_network_error") from exc
        if not response.ok:
            raise IngestError(f"google_http_{response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise IngestError("google_invalid_json") from exc
        if not isinstance(payload, dict) or "error" in payload or payload.get("spreadsheetId") != book:
            raise IngestError("google_invalid_response")
        sheets = payload.get("sheets")
        if not isinstance(sheets, list):
            raise IngestError("google_invalid_response")

        # GridData supplies sheet title and start coordinate, not an ending A1.
        # Match each requested origin exactly once; pad only trailing blank space.
        result = {}
        seen_sheets = set()
        for sheet in sheets:
            properties = sheet.get("properties") if isinstance(sheet, dict) else None
            title = properties.get("title") if isinstance(properties, dict) else None
            if not isinstance(title, str) or title in seen_sheets:
                raise IngestError("google_invalid_response")
            seen_sheets.add(title)
            grids = sheet.get("data")
            if not isinstance(grids, list) or not grids:
                raise IngestError("google_invalid_response")
            for grid in grids:
                if not isinstance(grid, dict):
                    raise IngestError("google_invalid_response")
                row, col = grid.get("startRow", 0), grid.get("startColumn", 0)
                if type(row) is not int or type(col) is not int:
                    raise IngestError("google_invalid_response")
                spec = expected.pop((title, row, col), None)
                if spec is None:
                    raise IngestError("google_invalid_response")
                result[spec.key] = _formatted_grid_values(grid, spec)
        if expected:
            raise IngestError("google_invalid_response")
        return result

    def modified_at(self, spreadsheet_id: str) -> datetime | None:
        url = f"https://www.googleapis.com/drive/v3/files/{quote(spreadsheet_id, safe='')}"
        try:
            response = self._get(url, {"fields": "modifiedTime"})
        except (requests.RequestException, TransportError):
            LOG.warning("drive_metadata_unavailable error_code=drive_network_error")
            return None
        if not response.ok:
            LOG.warning("drive_metadata_unavailable error_code=drive_http_%s", response.status_code)
            return None
        try:
            modified_time = response.json().get("modifiedTime")
            return datetime.fromisoformat(modified_time.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            LOG.warning("drive_metadata_unavailable error_code=drive_invalid_response")
            return None


def parse_as_of_date(value: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    raise IngestError("invalid_explicit_as_of_date")


def normalize_card(
    object_id: str,
    sheet_name: str,
    rows: list[list[str]],
) -> dict[str, Any]:
    title = rows[0][0].strip()
    if not title:
        raise IngestError("missing_object_title")
    if not rows[2][0].strip() or not rows[3][0].strip():
        raise IngestError("missing_required_status_fields")
    labels = [normalized_object_title(row[0]) for row in rows if any(cell.strip() for cell in row)]
    if "" in labels or len(set(labels)) != len(labels):
        raise IngestError("status_block_label_invalid")
    raw = rows
    return {
        "object_id": object_id,
        "title": title,
        "short_status": rows[2][1].strip() or None,
        "topic_status": rows[3][1].strip() or None,
        "basis": rows[5][1].strip() or None,
        "description": rows[6][1].strip() or None,
        "as_of_date": parse_as_of_date(rows[1][1]),
        "source_key": "status",
        "source_sheet": sheet_name,
        "source_hash": canonical_hash(raw),
        "raw_rows": raw,
        "blocks": [
            {
                "block_key": "label-" + canonical_hash(normalized_object_title(row[0])),
                "label": row[0].strip() or None,
                "value": row[1].strip() or None,
                "position": position + 1,
                "raw_row": row,
            }
            for position, row in enumerate(rows)
            if row[0].strip() or row[1].strip()
        ],
    }


def parse_mail_date(value: str, *, optional: bool = False) -> date | None:
    value = value.strip()
    if not value:
        if optional:
            return None
        raise IngestError("mail_date_missing")
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    raise IngestError("mail_invalid_date")


def normalized_object_title(value: str) -> str:
    return " ".join(value.casefold().split())


def normalize_mail_records(
    values: dict[str, list[list[str]]], objects: list[dict[str, Any]], sections: list[dict[str, Any]],
    links: dict[tuple[str, str, str], str] | None = None,
) -> list[dict[str, Any]]:
    objects_by_title: dict[str, str] = {}
    if links is None:
        for item in objects:
            key = normalized_object_title(item["title"])
            if not key or key in objects_by_title:
                raise IngestError("mail_object_title_ambiguous")
            objects_by_title[key] = item["object_id"]

    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for section in sections:
        first_record = len(records)
        for offset, row in enumerate(values[f"mail.{section['key']}"]):
            if not any(cell.strip() for cell in row):
                continue
            direction, number, mail_date, sender, recipient, content, deadline, comment = row[:8]
            direction = direction.strip().casefold()
            if direction not in {"вх", "исх"}:
                raise IngestError("mail_direction_invalid")
            if links is not None and not any(cell.strip() for cell in row[1:]):
                continue
            if not all(cell.strip() for cell in (number, sender, recipient, content)):
                raise IngestError("mail_required_field_missing")
            if links is None:
                title = normalized_object_title(row[8])
                if not title:
                    raise IngestError("mail_required_field_missing")
                object_id = objects_by_title.get(title)
            else:
                object_id = links.get((section["key"], direction, number.strip().casefold()))
            if object_id is None:
                raise IngestError("mail_object_not_found")
            mail_id = canonical_hash([object_id, direction, number.strip().casefold()])
            if mail_id in seen_ids:
                raise IngestError("mail_number_duplicate")
            seen_ids.add(mail_id)
            records.append(
                {
                    "mail_id": mail_id,
                    "object_id": object_id,
                    "direction": direction,
                    "number": number.strip(),
                    "mail_date": parse_mail_date(mail_date),
                    "sender": sender.strip(),
                    "recipient": recipient.strip(),
                    "content": content.strip(),
                    "control_deadline": parse_mail_date(deadline, optional=True),
                    "status_comment": comment.strip() or None,
                    "source_section": section["label"],
                    "position": section["first_row"] + offset,
                }
            )
        if len(records) - first_record < section["minimum_rows"]:
            raise IngestError("mail_section_incomplete")
    return records


def load_source(
    reader: SheetsReader,
    layout: dict[str, Any],
    specs: list[RangeSpec],
) -> tuple[
    dict[str, list[list[str]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, datetime | None],
]:
    values = reader.read_ranges(specs)
    headers = [value.strip().casefold() for value in values["mail.headers"][0]]
    links = mail_object_links(layout)
    if links is None:
        valid_header = headers == EXPECTED_MAIL_HEADERS and values["mail.current_header"][0][0].strip().casefold() == "объект"
    else:
        valid_header = headers == EXPECTED_MAIL_HEADERS[:-1]
    if not valid_header:
        raise IngestError("mail_register_header_mismatch")
    objects = []
    for card in layout["objects"]:
        item = normalize_card(card["id"], card["sheet"], values[f"status.{card['id']}"])
        if len(item["blocks"]) < card["minimum_blocks"]:
            raise IngestError("status_card_incomplete")
        objects.append(item)
    mail_records = normalize_mail_records(values, objects, layout["mail"]["sections"], links)
    source_ids = {spec.source_key: spec.spreadsheet_id for spec in specs}
    by_book = {book: reader.modified_at(book) for book in dict.fromkeys(source_ids.values())}
    modified_times = {key: by_book[book] for key, book in source_ids.items()}
    return values, objects, mail_records, modified_times
