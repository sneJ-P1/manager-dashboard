from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import psycopg2
import requests
from google.auth.exceptions import TransportError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from psycopg2.extras import Json


LOG = logging.getLogger("dashboard_ingest")
ADVISORY_LOCK_ID = 78111001
GOOGLE_TIMEOUT = (12, 25)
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
        header_rows = [mail["header_row"], mail["current_object_header_row"]]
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
    return layout


def range_specs(layout: dict[str, Any]) -> list[RangeSpec]:
    status_id = required("STATUS_SPREADSHEET_ID")
    mail_id = required("MAIL_REGISTER_SPREADSHEET_ID")
    def quoted_sheet(name: str) -> str:
        return "'" + name.replace("'", "''") + "'"

    mail = layout["mail"]
    sheet = quoted_sheet(mail["sheet"])
    header = mail["header_row"]
    current_header = mail["current_object_header_row"]
    return [
        *(
            RangeSpec(f"status.{item['id']}", "status", status_id,
                      f"{quoted_sheet(item['sheet'])}!A1:B{item['last_row']}", item["last_row"], 2)
            for item in layout["objects"]
        ),
        RangeSpec("mail.headers", "mail_register", mail_id, f"{sheet}!A{header}:I{header}", 1, 9),
        RangeSpec("mail.current_header", "mail_register", mail_id, f"{sheet}!I{current_header}", 1, 1),
        *(
            RangeSpec(f"mail.{part['key']}", "mail_register", mail_id,
                      f"{sheet}!A{part['first_row']}:I{part['last_row']}",
                      part["last_row"] - part["first_row"] + 1, 9)
            for part in mail["sections"]
        ),
    ]


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def pad_values(values: list[list[Any]], rows: int, columns: int) -> list[list[str]]:
    if len(values) > rows:
        raise IngestError("google_response_out_of_range")
    padded: list[list[str]] = []
    for row in values:
        if not isinstance(row, list) or len(row) > columns or any(
            value is not None and not isinstance(value, (str, int, float, bool)) for value in row
        ):
            raise IngestError("google_invalid_row")
        normalized = ["" if value is None else str(value) for value in row]
        normalized.extend([""] * (columns - len(normalized)))
        padded.append(normalized)
    padded.extend([[""] * columns for _ in range(rows - len(padded))])
    return padded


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

    def read(self, spec: RangeSpec) -> list[list[str]]:
        url = (
            "https://sheets.googleapis.com/v4/spreadsheets/"
            f"{spec.spreadsheet_id}/values/{quote(spec.range_a1, safe='')}"
        )
        params = {
            "valueRenderOption": "FORMATTED_VALUE",
            "dateTimeRenderOption": "FORMATTED_STRING",
        }
        for attempt in range(3):
            try:
                response = self.session.get(url, params=params, timeout=GOOGLE_TIMEOUT)
            except (requests.RequestException, TransportError) as exc:
                if attempt < 2:
                    time.sleep(2**attempt)
                    continue
                raise IngestError("google_network_error") from exc
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2**attempt)
                continue
            if not response.ok:
                raise IngestError(f"google_http_{response.status_code}")
            try:
                payload = response.json()
            except ValueError as exc:
                raise IngestError("google_invalid_json") from exc
            if not isinstance(payload, dict) or "error" in payload:
                raise IngestError("google_invalid_response")
            values = payload.get("values", [])
            if not isinstance(values, list):
                raise IngestError("google_invalid_values")
            return pad_values(values, spec.rows, spec.columns)
        raise IngestError("google_retry_exhausted")

    def modified_at(self, spreadsheet_id: str) -> datetime | None:
        url = f"https://www.googleapis.com/drive/v3/files/{spreadsheet_id}"
        for attempt in range(3):
            try:
                response = self.session.get(
                    url, params={"fields": "modifiedTime"}, timeout=GOOGLE_TIMEOUT
                )
            except (requests.RequestException, TransportError):
                if attempt < 2:
                    time.sleep(2**attempt)
                    continue
                LOG.warning("drive_metadata_unavailable error_code=drive_network_error")
                return None
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2**attempt)
                continue
            if not response.ok:
                LOG.warning(
                    "drive_metadata_unavailable error_code=drive_http_%s",
                    response.status_code,
                )
                return None
            try:
                modified_time = response.json().get("modifiedTime")
                if not modified_time:
                    raise ValueError("missing_modified_time")
                return datetime.fromisoformat(modified_time.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                LOG.warning("drive_metadata_unavailable error_code=drive_invalid_response")
                return None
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
    values: dict[str, list[list[str]]], objects: list[dict[str, Any]], sections: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    objects_by_title: dict[str, str] = {}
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
            direction, number, mail_date, sender, recipient, content, deadline, comment, object_title = row
            direction = direction.strip().casefold()
            if direction not in {"вх", "исх"}:
                raise IngestError("mail_direction_invalid")
            if not all((number.strip(), sender.strip(), recipient.strip(), content.strip(), object_title.strip())):
                raise IngestError("mail_required_field_missing")
            object_id = objects_by_title.get(normalized_object_title(object_title))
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
    values = {spec.key: reader.read(spec) for spec in specs}
    headers = [value.strip().casefold() for value in values["mail.headers"][0]]
    if headers != EXPECTED_MAIL_HEADERS or values["mail.current_header"][0][0].strip().casefold() != "объект":
        raise IngestError("mail_register_header_mismatch")
    objects = []
    for card in layout["objects"]:
        item = normalize_card(card["id"], card["sheet"], values[f"status.{card['id']}"])
        if len(item["blocks"]) < card["minimum_blocks"]:
            raise IngestError("status_card_incomplete")
        objects.append(item)
    mail_records = normalize_mail_records(values, objects, layout["mail"]["sections"])
    source_ids = {spec.source_key: spec.spreadsheet_id for spec in specs}
    modified_times = {
        source_key: reader.modified_at(spreadsheet_id)
        for source_key, spreadsheet_id in source_ids.items()
    }
    return values, objects, mail_records, modified_times


def validate_replacement(
    cursor: psycopg2.extensions.cursor,
    objects: list[dict[str, Any]],
    mail: list[dict[str, Any]],
    content_hash: str,
    confirmed_hash: str | None,
    run_id: uuid.UUID,
) -> None:
    cursor.execute("SELECT object_id FROM object_current")
    if {row[0] for row in cursor} - {item["object_id"] for item in objects}:
        raise IngestError("source_object_missing")

    # Keep keys from existing snapshots when the named block or letter is the same.
    cursor.execute("SELECT object_id, block_key, label FROM status_block_current")
    existing_blocks = {(row[0], normalized_object_title(row[2] or "")): row[1] for row in cursor}
    incoming_blocks = set()
    for item in objects:
        for block in item["blocks"]:
            key = (item["object_id"], normalized_object_title(block["label"]))
            incoming_blocks.add(key)
            block["block_key"] = existing_blocks.get(key, block["block_key"])

    cursor.execute("SELECT object_id, direction, number, mail_id FROM mail_current")
    existing_mail = {}
    for object_id, direction, number, mail_id in cursor:
        key = (object_id, direction, number.strip().casefold())
        if key in existing_mail:
            raise IngestError("existing_mail_identity_ambiguous")
        existing_mail[key] = mail_id
    incoming_mail = set()
    for record in mail:
        key = (record["object_id"], record["direction"], record["number"].casefold())
        incoming_mail.add(key)
        record["mail_id"] = existing_mail.get(key, record["mail_id"])

    missing_blocks = len(existing_blocks.keys() - incoming_blocks)
    missing_mail = len(existing_mail.keys() - incoming_mail)
    if missing_blocks or missing_mail:
        if confirmed_hash != content_hash:
            LOG.warning(
                "source_removal_requires_confirmation run_id=%s blocks=%d mail=%d confirmation=%s",
                run_id, missing_blocks, missing_mail, content_hash,
            )
            raise IngestError("source_removal_requires_confirmation")
        LOG.info("source_removal_confirmed run_id=%s blocks=%d mail=%d", run_id, missing_blocks, missing_mail)


def db_connect() -> psycopg2.extensions.connection:
    return psycopg2.connect(
        host=required("DASHBOARD_DB_HOST"),
        port=int(os.environ.get("DASHBOARD_DB_PORT", "5432")),
        dbname=os.environ.get("DASHBOARD_DB_NAME", "dashboard_data"),
        user=os.environ.get("DASHBOARD_DB_USER", "dashboard_ingest"),
        password=required("DASHBOARD_DB_PASSWORD"),
        connect_timeout=5,
        application_name="manager-dashboard-ingest",
    )


def json_value(value: Any) -> Json:
    if isinstance(value, date):
        value = value.isoformat()
    return Json(value, dumps=lambda item: json.dumps(item, ensure_ascii=False))


def update_source_state(
    cursor: psycopg2.extensions.cursor,
    source_key: str,
    content_hash: str,
    source_modified_at: datetime | None,
    run_id: uuid.UUID,
    now: datetime,
) -> None:
    cursor.execute(
        """
        INSERT INTO source_state
            (source_key, content_hash, source_modified_at, last_success_at,
             last_change_observed_at, last_run_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (source_key) DO UPDATE SET
            source_modified_at = EXCLUDED.source_modified_at,
            last_change_observed_at = CASE
                WHEN source_state.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                THEN EXCLUDED.last_change_observed_at
                ELSE source_state.last_change_observed_at
            END,
            content_hash = EXCLUDED.content_hash,
            last_success_at = EXCLUDED.last_success_at,
            last_run_id = EXCLUDED.last_run_id
        """,
        (source_key, content_hash, source_modified_at, now, now, str(run_id)),
    )


def update_range(
    cursor: psycopg2.extensions.cursor,
    spec: RangeSpec,
    values: list[list[str]],
    now: datetime,
) -> None:
    content_hash = canonical_hash(values)
    cursor.execute(
        """
        INSERT INTO source_range_current
            (range_key, source_key, spreadsheet_id, range_a1, values_json,
             content_hash, last_checked_at, last_changed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (range_key) DO UPDATE SET
            source_key = EXCLUDED.source_key,
            spreadsheet_id = EXCLUDED.spreadsheet_id,
            range_a1 = EXCLUDED.range_a1,
            values_json = EXCLUDED.values_json,
            last_changed_at = CASE
                WHEN source_range_current.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                THEN EXCLUDED.last_changed_at
                ELSE source_range_current.last_changed_at
            END,
            content_hash = EXCLUDED.content_hash,
            last_checked_at = EXCLUDED.last_checked_at
        """,
        (
            spec.key,
            spec.source_key,
            spec.spreadsheet_id,
            spec.range_a1,
            Json(values, dumps=lambda item: json.dumps(item, ensure_ascii=False)),
            content_hash,
            now,
            now,
        ),
    )


def update_object(
    cursor: psycopg2.extensions.cursor,
    item: dict[str, Any],
    run_id: uuid.UUID,
    now: datetime,
) -> None:
    cursor.execute(
        "SELECT source_hash, source_sheet FROM object_current WHERE object_id = %s FOR UPDATE",
        (item["object_id"],),
    )
    old_hash_row = cursor.fetchone()
    if old_hash_row == (item["source_hash"], item["source_sheet"]):
        return

    cursor.execute(
        """
        SELECT title, topic_status, short_status, basis, description, as_of_date
        FROM object_current WHERE object_id = %s
        """,
        (item["object_id"],),
    )
    previous = cursor.fetchone()
    fields = ["title", "topic_status", "short_status", "basis", "description", "as_of_date"]
    current_values = [item[field] for field in fields]
    if previous:
        for field, before, after in zip(fields, previous, current_values):
            before_value = before.isoformat() if isinstance(before, date) else before
            after_value = after.isoformat() if isinstance(after, date) else after
            if before_value != after_value:
                cursor.execute(
                    """
                    INSERT INTO change_event
                        (run_id, object_id, entity_type, entity_key, field_key,
                         previous_value, new_value, detected_at)
                    VALUES (%s, %s, 'object', %s, %s, %s, %s, %s)
                    """,
                    (
                        str(run_id),
                        item["object_id"],
                        item["object_id"],
                        field,
                        json_value(before_value),
                        json_value(after_value),
                        now,
                    ),
                )

    cursor.execute(
        """
        INSERT INTO object_current
            (object_id, title, topic_status, short_status, basis, description,
             as_of_date, source_key, source_sheet, source_hash, raw_rows, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (object_id) DO UPDATE SET
            title = EXCLUDED.title,
            topic_status = EXCLUDED.topic_status,
            short_status = EXCLUDED.short_status,
            basis = EXCLUDED.basis,
            description = EXCLUDED.description,
            as_of_date = EXCLUDED.as_of_date,
            source_key = EXCLUDED.source_key,
            source_sheet = EXCLUDED.source_sheet,
            source_hash = EXCLUDED.source_hash,
            raw_rows = EXCLUDED.raw_rows,
            updated_at = EXCLUDED.updated_at
        """,
        (
            item["object_id"],
            item["title"],
            item["topic_status"],
            item["short_status"],
            item["basis"],
            item["description"],
            item["as_of_date"],
            item["source_key"],
            item["source_sheet"],
            item["source_hash"],
            Json(item["raw_rows"], dumps=lambda value: json.dumps(value, ensure_ascii=False)),
            now,
        ),
    )

    cursor.execute(
        "SELECT block_key, label, value FROM status_block_current WHERE object_id = %s",
        (item["object_id"],),
    )
    previous_blocks = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
    current_blocks = {
        block["block_key"]: (block["label"], block["value"]) for block in item["blocks"]
    }
    for block_key in sorted(set(previous_blocks) | set(current_blocks)):
        before = previous_blocks.get(block_key)
        after = current_blocks.get(block_key)
        if before != after:
            cursor.execute(
                """
                INSERT INTO change_event
                    (run_id, object_id, entity_type, entity_key, field_key,
                     previous_value, new_value, detected_at)
                VALUES (%s, %s, 'status_block', %s, 'content', %s, %s, %s)
                """,
                (
                    str(run_id),
                    item["object_id"],
                    block_key,
                    json_value(before),
                    json_value(after),
                    now,
                ),
            )
    cursor.execute("DELETE FROM status_block_current WHERE object_id = %s", (item["object_id"],))
    for block in item["blocks"]:
        cursor.execute(
            """
            INSERT INTO status_block_current
                (object_id, block_key, label, value, position, raw_row, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                item["object_id"],
                block["block_key"],
                block["label"],
                block["value"],
                block["position"],
                Json(block["raw_row"], dumps=lambda value: json.dumps(value, ensure_ascii=False)),
                now,
            ),
        )


def replace_mail_current(
    cursor: psycopg2.extensions.cursor,
    records: list[dict[str, Any]],
    now: datetime,
) -> None:
    cursor.execute("DELETE FROM mail_current")
    if not records:
        return
    cursor.executemany(
        """
        INSERT INTO mail_current
            (mail_id, object_id, direction, number, mail_date, sender, recipient,
             content, control_deadline, status_comment, source_section, position, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            (
                item["mail_id"], item["object_id"], item["direction"], item["number"],
                item["mail_date"], item["sender"], item["recipient"], item["content"],
                item["control_deadline"], item["status_comment"], item["source_section"],
                item["position"], now,
            )
            for item in records
        ],
    )


def sync_once(confirmed_hash: str | None = None) -> bool:
    run_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    try:
        conn = db_connect()
    except Exception as exc:
        LOG.error("sync_failed run_id=%s error_code=%s", run_id, type(exc).__name__.lower())
        return False
    locked = False
    try:
        try:
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
                    locked = bool(cursor.fetchone()[0])
                    cursor.execute(
                        """
                        INSERT INTO source_ingest_run (run_id, started_at, completed_at, status, error_code)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (str(run_id), started_at, None if locked else datetime.now(timezone.utc),
                         "running" if locked else "failed", None if locked else "poll_or_publish_in_progress"),
                    )
        except Exception as exc:
            conn.rollback()
            LOG.error("sync_failed run_id=%s error_code=%s", run_id, type(exc).__name__.lower())
            return False
        if not locked:
            LOG.info("sync_skipped run_id=%s reason=already_running", run_id)
            return False
        try:
            layout = read_layout()
            specs = range_specs(layout)
            values, objects, mail_records, modified_times = load_source(SheetsReader(), layout, specs)
            now = datetime.now(timezone.utc)
            source_hashes = {
                source_key: canonical_hash(
                    {spec.key: values[spec.key] for spec in specs if spec.source_key == source_key}
                )
                for source_key in {spec.source_key for spec in specs}
            }
            layout_hash = canonical_hash(layout)
            overall_hash = canonical_hash({
                "layout": layout_hash,
                "sources": source_hashes,
                "books": {spec.source_key: spec.spreadsheet_id for spec in specs},
            })
            with conn:
                with conn.cursor() as cursor:
                    validate_replacement(cursor, objects, mail_records, overall_hash, confirmed_hash, run_id)
                    for source_key, source_hash in source_hashes.items():
                        update_source_state(
                            cursor,
                            source_key,
                            source_hash,
                            modified_times.get(source_key),
                            run_id,
                            now,
                        )
                    for spec in specs:
                        update_range(cursor, spec, values[spec.key], now)
                    cursor.execute(
                        "DELETE FROM source_range_current WHERE NOT (range_key = ANY(%s))",
                        ([spec.key for spec in specs],),
                    )
                    for item in objects:
                        update_object(cursor, item, run_id, now)
                    replace_mail_current(cursor, mail_records, now)
                    cursor.execute(
                        """
                        UPDATE source_ingest_run
                        SET completed_at = %s, status = 'succeeded', range_count = %s,
                            object_count = %s, content_hash = %s, error_code = NULL,
                            source_layout_hash = %s
                        WHERE run_id = %s
                        """,
                        (now, len(specs), len(objects), overall_hash, layout_hash, str(run_id)),
                    )
            LOG.info(
                "sync_succeeded run_id=%s ranges=%d objects=%d content_hash=%s duration_ms=%d",
                run_id,
                len(specs),
                len(objects),
                overall_hash,
                int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000),
            )
            return True
        except Exception as exc:
            code = exc.code if isinstance(exc, IngestError) else type(exc).__name__.lower()
            completed_at = datetime.now(timezone.utc)
            try:
                with conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """
                            UPDATE source_ingest_run
                            SET completed_at = %s, status = 'failed', error_code = %s
                            WHERE run_id = %s
                            """,
                            (completed_at, code[:80], str(run_id)),
                        )
            except psycopg2.Error as log_error:
                LOG.error("sync_log_failed run_id=%s error_code=%s", run_id, type(log_error).__name__.lower())
            LOG.error("sync_failed run_id=%s error_code=%s", run_id, code)
            return False
    finally:
        if locked:
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))
                conn.commit()
            except psycopg2.Error:
                conn.rollback()
        conn.close()


def rollback_publication(
    conn: psycopg2.extensions.connection, report_week: date, revision: int, run_id: uuid.UUID,
) -> None:
    with conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE published_snapshot AS published
                SET snapshot_id = snapshot.snapshot_id, updated_at = CURRENT_TIMESTAMP
                FROM weekly_snapshot AS snapshot
                WHERE published.report_week = %s AND snapshot.report_week = published.report_week
                  AND snapshot.revision = %s
                """,
                (report_week, revision),
            )
            if cursor.rowcount != 1:
                raise IngestError("snapshot_revision_not_found")
            cursor.execute(
                """
                UPDATE source_ingest_run
                SET status = 'succeeded', completed_at = CURRENT_TIMESTAMP
                WHERE run_id = %s
                """,
                (str(run_id),),
            )


def publish_once(
    report_week: date, as_of_date: date | None, *, revision: int | None = None, reason: str | None = None,
) -> bool:
    run_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    try:
        conn = db_connect()
    except Exception as exc:
        LOG.error("publish_failed run_id=%s error_code=%s", run_id, type(exc).__name__.lower())
        return False

    locked = False
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO source_ingest_run
                        (run_id, started_at, status, run_type, requested_week,
                         publication_revision, rollback_reason)
                    VALUES (%s, %s, 'running', 'publish', %s, %s, %s)
                    """,
                    (str(run_id), started_at, report_week, revision, reason),
                )

        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
            locked = bool(cursor.fetchone()[0])
        conn.commit()
        if not locked:
            raise IngestError("poll_or_publish_in_progress")
        if report_week.weekday() != 0:
            raise IngestError("report_week_must_be_monday")
        if revision is not None:
            rollback_publication(conn, report_week, revision, run_id)
            LOG.info("rollback_succeeded run_id=%s week=%s revision=%s", run_id, report_week, revision)
            return True
        if as_of_date is None:
            raise IngestError("publication_date_missing")

        with conn:
            with conn.cursor() as cursor:
                layout = read_layout()
                layout_hash = canonical_hash(layout)
                specs = range_specs(layout)
                expected_source_keys = {spec.source_key for spec in specs}
                expected_range_keys = {spec.key for spec in specs}

                cursor.execute(
                    """
                    SELECT source_key, last_success_at,
                           last_success_at > CURRENT_TIMESTAMP - INTERVAL '30 minutes',
                           run.source_layout_hash
                    FROM source_state AS state
                    JOIN source_ingest_run AS run ON run.run_id = state.last_run_id
                    ORDER BY source_key
                    """
                )
                source_rows = cursor.fetchall()
                if {row[0] for row in source_rows} != expected_source_keys:
                    raise IngestError("snapshot_sources_incomplete")
                if any(not row[2] for row in source_rows):
                    raise IngestError("snapshot_sources_stale")
                if any(row[3] != layout_hash for row in source_rows):
                    raise IngestError("snapshot_source_layout_changed")

                cursor.execute(
                    """
                    SELECT r.range_key, r.source_key, r.spreadsheet_id, r.range_a1
                    FROM source_range_current AS r JOIN source_state AS s USING (source_key)
                    WHERE r.last_checked_at = s.last_success_at
                    """
                )
                if set(cursor.fetchall()) != {
                    (spec.key, spec.source_key, spec.spreadsheet_id, spec.range_a1) for spec in specs
                }:
                    raise IngestError("snapshot_ranges_incomplete")

                cursor.execute(
                    """
                    SELECT object_id, title, topic_status, short_status, basis,
                           description, as_of_date, source_key, source_sheet, source_hash
                    FROM object_current
                    ORDER BY object_id
                    """
                )
                object_rows = cursor.fetchall()
                expected_object_ids = {item["id"] for item in layout["objects"]}
                if {row[0] for row in object_rows} != expected_object_ids:
                    raise IngestError("snapshot_objects_incomplete")

                cursor.execute(
                    """
                    SELECT object_id, block_key, label, value, position
                    FROM status_block_current
                    ORDER BY object_id, position, block_key
                    """
                )
                block_rows = cursor.fetchall()
                if not block_rows:
                    raise IngestError("snapshot_status_blocks_empty")

                cursor.execute(
                    """
                    SELECT mail_id, object_id, direction, number, mail_date, sender,
                           recipient, content, control_deadline, status_comment,
                           source_section, position
                    FROM mail_current
                    ORDER BY object_id, mail_date, position, mail_id
                    """
                )
                mail_rows = cursor.fetchall()

                objects = [
                    {
                        "object_id": row[0],
                        "title": row[1],
                        "topic_status": row[2],
                        "short_status": row[3],
                        "basis": row[4],
                        "description": row[5],
                        "as_of_date": row[6].isoformat() if row[6] else None,
                        "source_key": row[7],
                        "source_sheet": row[8],
                        "source_hash": row[9].strip(),
                    }
                    for row in object_rows
                ]
                blocks = [
                    {
                        "object_id": row[0],
                        "block_key": row[1],
                        "label": row[2],
                        "value": row[3],
                        "position": row[4],
                    }
                    for row in block_rows
                ]
                mail = [
                    {
                        "mail_id": row[0],
                        "object_id": row[1],
                        "direction": row[2],
                        "number": row[3],
                        "mail_date": row[4].isoformat(),
                        "sender": row[5],
                        "recipient": row[6],
                        "content": row[7],
                        "control_deadline": row[8].isoformat() if row[8] else None,
                        "status_comment": row[9],
                        "source_section": row[10],
                        "position": row[11],
                    }
                    for row in mail_rows
                ]
                hash_objects = [
                    {key: value for key, value in item.items() if key != "source_hash"}
                    for item in objects
                ]
                content_hash = canonical_hash(
                    {"objects": hash_objects, "status_blocks": blocks, "mail": mail}
                )

                cursor.execute(
                    """
                    SELECT snapshot.snapshot_id, snapshot.revision, snapshot.content_hash, snapshot.as_of_date
                    FROM published_snapshot AS published
                    JOIN weekly_snapshot AS snapshot
                      ON snapshot.report_week = published.report_week
                     AND snapshot.snapshot_id = published.snapshot_id
                    WHERE published.report_week = %s
                    FOR UPDATE OF published
                    """,
                    (report_week,),
                )
                current = cursor.fetchone()
                if current and current[2].strip() == content_hash and current[3] == as_of_date:
                    snapshot_id, revision = current[0], current[1]
                    created = False
                else:
                    cursor.execute(
                        "SELECT COALESCE(MAX(revision), 0) + 1 FROM weekly_snapshot WHERE report_week = %s",
                        (report_week,),
                    )
                    revision = int(cursor.fetchone()[0])
                    snapshot_id = uuid.uuid4()
                    cursor.execute(
                        """
                        INSERT INTO weekly_snapshot
                            (snapshot_id, report_week, revision, as_of_date,
                             published_at, content_hash, created_from_run_id)
                        VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP, %s, %s)
                        """,
                        (str(snapshot_id), report_week, revision, as_of_date, content_hash, str(run_id)),
                    )
                    cursor.executemany(
                        """
                        INSERT INTO weekly_object_snapshot
                            (snapshot_id, object_id, title, topic_status, short_status,
                             basis, description, as_of_date, source_key, source_sheet, source_hash)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        [
                            (
                                str(snapshot_id), row[0], row[1], row[2], row[3], row[4], row[5],
                                row[6], row[7], row[8], row[9].strip(),
                            )
                            for row in object_rows
                        ],
                    )
                    cursor.executemany(
                        """
                        INSERT INTO weekly_status_block_snapshot
                            (snapshot_id, object_id, block_key, label, value, position)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        [(str(snapshot_id), *row) for row in block_rows],
                    )
                    if mail_rows:
                        cursor.executemany(
                            """
                            INSERT INTO weekly_mail_snapshot
                                (snapshot_id, mail_id, object_id, direction, number, mail_date,
                                 sender, recipient, content, control_deadline, status_comment,
                                 source_section, position)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            [(str(snapshot_id), *row) for row in mail_rows],
                        )
                    cursor.execute(
                        """
                        INSERT INTO published_snapshot (report_week, snapshot_id, updated_at)
                        VALUES (%s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (report_week) DO UPDATE SET
                            snapshot_id = EXCLUDED.snapshot_id,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (report_week, str(snapshot_id)),
                    )
                    created = True

                cursor.execute(
                    """
                    UPDATE source_ingest_run
                    SET completed_at = CURRENT_TIMESTAMP, status = 'succeeded',
                        range_count = %s, object_count = %s, content_hash = %s, error_code = NULL,
                        publication_revision = %s
                    WHERE run_id = %s
                    """,
                    (len(expected_range_keys), len(objects), content_hash, revision, str(run_id)),
                )

        LOG.info(
            "publish_succeeded run_id=%s week=%s revision=%s snapshot_id=%s objects=%s blocks=%s created=%s",
            run_id,
            report_week.isoformat(),
            revision,
            snapshot_id,
            len(objects),
            len(blocks),
            str(created).lower(),
        )
        return True
    except Exception as exc:
        conn.rollback()
        code = exc.code if isinstance(exc, IngestError) else type(exc).__name__.lower()
        try:
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE source_ingest_run
                        SET completed_at = CURRENT_TIMESTAMP, status = 'failed', error_code = %s
                        WHERE run_id = %s
                        """,
                        (code[:80], str(run_id)),
                    )
        except psycopg2.Error as log_error:
            conn.rollback()
            LOG.error(
                "publish_log_failed run_id=%s error_code=%s",
                run_id,
                type(log_error).__name__.lower(),
            )
        LOG.error("publish_failed run_id=%s error_code=%s", run_id, code)
        return False
    finally:
        if locked:
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))
                conn.commit()
            except psycopg2.Error:
                conn.rollback()
        conn.close()


def parse_cli_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from exc


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Read approved Google Sheets ranges and publish weekly snapshots")
    parser.add_argument("command", choices=("once", "serve", "publish", "rollback", "report"), nargs="?", default="serve")
    parser.add_argument("--week", type=parse_cli_date)
    parser.add_argument("--as-of-date", type=parse_cli_date)
    parser.add_argument("--sample", action="store_true", help="Build a saved sample from the latest published week; never contact SMTP")
    parser.add_argument("--confirm-removals", help="Confirm the exact input fingerprint reported by a rejected poll")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--reason")
    args = parser.parse_args()
    if args.command != "rollback" and (args.revision is not None or args.reason is not None):
        parser.error("--revision and --reason are only valid with rollback")
    if args.confirm_removals is not None and (
        args.command != "once" or not re.fullmatch(r"[a-f0-9]{64}", args.confirm_removals)
    ):
        parser.error("--confirm-removals requires once and a SHA-256 fingerprint")
    if args.command == "once":
        if args.week is not None or args.as_of_date is not None or args.sample:
            parser.error("once accepts only --confirm-removals")
        return 0 if sync_once(args.confirm_removals) else 1
    if args.command == "rollback":
        if (
            args.week is None or args.revision is None or args.revision <= 0
            or not args.reason or not 1 <= len(args.reason.strip()) <= 200
            or args.as_of_date is not None or args.sample
        ):
            parser.error("rollback requires --week, a positive --revision and --reason up to 200 characters")
        return 0 if publish_once(args.week, None, revision=args.revision, reason=args.reason.strip()) else 1
    if args.command == "publish":
        if args.week is None or args.as_of_date is None or args.sample:
            parser.error("publish requires --week and --as-of-date")
        return 0 if publish_once(args.week, args.as_of_date) else 1
    if args.command == "report":
        if args.as_of_date is not None or (args.sample and args.week is not None):
            parser.error("report accepts --week or --sample, not --as-of-date")
        from report import run_report

        return run_report(report_week=args.week, sample=args.sample)
    if args.week is not None or args.as_of_date is not None or args.sample:
        parser.error("--week, --as-of-date and --sample are only valid with publish or report")

    interval = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))
    if interval < 60:
        raise SystemExit("POLL_INTERVAL_SECONDS must be at least 60")
    while True:
        started = time.monotonic()
        sync_once()
        time.sleep(max(1, interval - int(time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
