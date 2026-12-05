from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import psycopg2
import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from psycopg2.extras import Json


LOG = logging.getLogger("dashboard_ingest")
ADVISORY_LOCK_ID = 78111001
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


def range_specs() -> list[RangeSpec]:
    status_id = required("STATUS_SPREADSHEET_ID")
    mail_id = required("MAIL_REGISTER_SPREADSHEET_ID")
    return [
        RangeSpec("status.garden", "status", status_id, "'Благоустройство теттритории'!A1:B23", 23, 2),
        RangeSpec("status.building", "status", status_id, "'Реконструкция здания'!A1:B18", 18, 2),
        RangeSpec("mail.headers", "mail_register", mail_id, "'Структура фиксации писем'!A4:I4", 1, 9),
        RangeSpec("mail.main", "mail_register", mail_id, "'Структура фиксации писем'!A5:I10", 6, 9),
        RangeSpec("mail.current", "mail_register", mail_id, "'Структура фиксации писем'!A13:I15", 3, 9),
    ]


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def pad_values(values: list[list[Any]], rows: int, columns: int) -> list[list[str]]:
    if len(values) > rows:
        raise IngestError("google_response_out_of_range")
    padded: list[list[str]] = []
    for row in values:
        normalized = ["" if value is None else str(value) for value in row[:columns]]
        normalized.extend([""] * (columns - len(normalized)))
        padded.append(normalized)
    padded.extend([[""] * columns for _ in range(rows - len(padded))])
    return padded


class SheetsReader:
    def __init__(self) -> None:
        key_file = Path(required("GOOGLE_SERVICE_ACCOUNT_FILE"))
        if not key_file.is_file():
            raise RuntimeError("missing_service_account_file")
        credentials = service_account.Credentials.from_service_account_file(
            str(key_file), scopes=GOOGLE_SCOPES
        )
        self.session = AuthorizedSession(credentials)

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
                response = self.session.get(url, params=params, timeout=(5, 25))
            except requests.RequestException as exc:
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
                    url, params={"fields": "modifiedTime"}, timeout=(5, 25)
                )
            except requests.RequestException:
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
                "block_key": f"row-{position + 1:02d}",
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
    values: dict[str, list[list[str]]], objects: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    objects_by_title: dict[str, str] = {}
    for item in objects:
        key = normalized_object_title(item["title"])
        if not key or key in objects_by_title:
            raise IngestError("mail_object_title_ambiguous")
        objects_by_title[key] = item["object_id"]

    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    sections = (
        ("mail.main", "main", "Основные письма", 5),
        ("mail.current", "current", "Текущая переписка", 13),
    )
    for range_key, section_key, section_label, first_sheet_row in sections:
        for offset, row in enumerate(values[range_key]):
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
            stable_part = f"{object_id}|{section_key}|{direction}|{number.strip().casefold()}"
            mail_id = hashlib.sha256(stable_part.encode("utf-8")).hexdigest()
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
                    "source_section": section_label,
                    "position": first_sheet_row + offset,
                }
            )
    return records


def load_source(
    reader: SheetsReader,
) -> tuple[
    dict[str, list[list[str]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, datetime | None],
]:
    specs = range_specs()
    values = {spec.key: reader.read(spec) for spec in specs}
    headers = [value.strip().casefold() for value in values["mail.headers"][0]]
    if headers != EXPECTED_MAIL_HEADERS:
        raise IngestError("mail_register_header_mismatch")
    objects = [
        normalize_card("pilot-object-01", "Благоустройство теттритории", values["status.garden"]),
        normalize_card("pilot-object-02", "Реконструкция здания", values["status.building"]),
    ]
    mail_records = normalize_mail_records(values, objects)
    source_ids = {spec.source_key: spec.spreadsheet_id for spec in specs}
    modified_times = {
        source_key: reader.modified_at(spreadsheet_id)
        for source_key, spreadsheet_id in source_ids.items()
    }
    return values, objects, mail_records, modified_times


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
            source_modified_at = COALESCE(
                EXCLUDED.source_modified_at, source_state.source_modified_at
            ),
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
        "SELECT source_hash FROM object_current WHERE object_id = %s FOR UPDATE",
        (item["object_id"],),
    )
    old_hash_row = cursor.fetchone()
    if old_hash_row and old_hash_row[0] == item["source_hash"]:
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


def sync_once() -> bool:
    run_id = uuid.uuid4()
    started_at = datetime.now(timezone.utc)
    try:
        conn = db_connect()
    except Exception as exc:
        LOG.error("sync_failed run_id=%s error_code=%s", run_id, type(exc).__name__.lower())
        return False
    locked = False
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
            locked = bool(cursor.fetchone()[0])
        if not locked:
            LOG.info("sync_skipped reason=already_running")
            return True

        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO source_ingest_run (run_id, started_at, status) VALUES (%s, %s, 'running')",
                    (str(run_id), started_at),
                )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            LOG.error("sync_failed run_id=%s error_code=%s", run_id, type(exc).__name__.lower())
            return False
        try:
            values, objects, mail_records, modified_times = load_source(SheetsReader())
            now = datetime.now(timezone.utc)
            specs = range_specs()
            source_hashes = {
                source_key: canonical_hash(
                    {spec.key: values[spec.key] for spec in specs if spec.source_key == source_key}
                )
                for source_key in {spec.source_key for spec in specs}
            }
            overall_hash = canonical_hash(source_hashes)
            with conn:
                with conn.cursor() as cursor:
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
                    for item in objects:
                        update_object(cursor, item, run_id, now)
                    replace_mail_current(cursor, mail_records, now)
                    cursor.execute(
                        """
                        UPDATE source_ingest_run
                        SET completed_at = %s, status = 'succeeded', range_count = %s,
                            object_count = %s, content_hash = %s, error_code = NULL
                        WHERE run_id = %s
                        """,
                        (now, len(specs), len(objects), overall_hash, str(run_id)),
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


def publish_once(report_week: date, as_of_date: date) -> bool:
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
                        (run_id, started_at, status, run_type, requested_week)
                    VALUES (%s, %s, 'running', 'publish', %s)
                    """,
                    (str(run_id), started_at, report_week),
                )

        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
            locked = bool(cursor.fetchone()[0])
        conn.commit()
        if not locked:
            raise IngestError("poll_or_publish_in_progress")
        if report_week.weekday() != 0:
            raise IngestError("report_week_must_be_monday")

        with conn:
            with conn.cursor() as cursor:
                specs = range_specs()
                expected_source_keys = {spec.source_key for spec in specs}
                expected_range_keys = {spec.key for spec in specs}

                cursor.execute(
                    """
                    SELECT source_key, last_success_at,
                           last_success_at >= CURRENT_TIMESTAMP - INTERVAL '30 minutes'
                    FROM source_state
                    ORDER BY source_key
                    """
                )
                source_rows = cursor.fetchall()
                if {row[0] for row in source_rows} != expected_source_keys:
                    raise IngestError("snapshot_sources_incomplete")
                if any(not row[2] for row in source_rows):
                    raise IngestError("snapshot_sources_stale")

                cursor.execute("SELECT range_key FROM source_range_current ORDER BY range_key")
                if {row[0] for row in cursor.fetchall()} != expected_range_keys:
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
                expected_object_ids = {"pilot-object-01", "pilot-object-02"}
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
                    SELECT snapshot.snapshot_id, snapshot.revision, snapshot.content_hash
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
                if current and current[2].strip() == content_hash:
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
                        range_count = %s, object_count = %s, content_hash = %s, error_code = NULL
                    WHERE run_id = %s
                    """,
                    (len(expected_range_keys), len(objects), content_hash, str(run_id)),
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
    parser.add_argument("command", choices=("once", "serve", "publish", "report"), nargs="?", default="serve")
    parser.add_argument("--week", type=parse_cli_date)
    parser.add_argument("--as-of-date", type=parse_cli_date)
    parser.add_argument("--sample", action="store_true", help="Build a saved sample from the latest published week; never contact SMTP")
    args = parser.parse_args()
    if args.command == "once":
        return 0 if sync_once() else 1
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
