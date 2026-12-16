from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timezone
from typing import Any, NamedTuple

import psycopg2
from psycopg2.extras import Json, execute_values

from pipeline_db import ADVISORY_LOCK_ID, db_connect
from sheets_source import IngestError, RangeSpec, SheetsReader, canonical_hash, normalized_object_title
from source import assert_compatible, format_name, load_source, range_specs, read_layout
from tasks import apply_tasks


LOG = logging.getLogger("dashboard_ingest")


class MailDelta(NamedTuple):
    changed: list[tuple]
    removed_ids: list[str]


def validate_replacement(
    cursor: psycopg2.extensions.cursor,
    objects: list[dict[str, Any]],
    mail: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    mode: str,
    content_hash: str,
    confirmed_hash: str | None,
    run_id: uuid.UUID,
) -> tuple[MailDelta, list[str]]:
    cursor.execute("SELECT object_id FROM object_current")
    if {row[0] for row in cursor} - {item["object_id"] for item in objects}:
        raise IngestError("source_object_missing")

    cursor.execute("SELECT object_id, block_key, label FROM status_block_current")
    if mode == "mtp-v2":
        missing_blocks = len({row[1] for row in cursor} - {
            block["block_key"] for item in objects for block in item["blocks"]
        })
        cursor.execute("SELECT task_id FROM task_current")
        removed_tasks = sorted({row[0] for row in cursor} - {row["task_id"] for row in tasks})
    else:
        # Legacy workbooks have no explicit ID: preserve existing label-based keys.
        existing_blocks = {(row[0], normalized_object_title(row[2] or "")): row[1] for row in cursor}
        incoming_blocks = set()
        for item in objects:
            for block in item["blocks"]:
                key = (item["object_id"], normalized_object_title(block["label"]))
                incoming_blocks.add(key)
                block["block_key"] = existing_blocks.get(key, block["block_key"])
        missing_blocks = len(existing_blocks.keys() - incoming_blocks)
        removed_tasks = []

    cursor.execute(
        """
        SELECT mail_id, object_id, direction, number, mail_date, sender, recipient,
               content, control_deadline, status_comment, source_section, position, source_attributes
        FROM mail_current
        """
    )
    columns = [column.name for column in cursor.description]
    existing_mail = {}
    for row in cursor:
        object_id, direction, number = row[1:4]
        key = row[0] if mode == "mtp-v2" else (object_id, direction, number.strip().casefold())
        if key in existing_mail:
            raise IngestError("existing_mail_identity_ambiguous")
        existing_mail[key] = row

    changed = []
    for record in mail:
        legacy_key = (record["object_id"], record["direction"], record["number"].casefold())
        key = record["mail_id"] if mode == "mtp-v2" else legacy_key
        previous = existing_mail.pop(key, None)
        if previous is not None:
            record["mail_id"] = previous[0]
        incoming = tuple(record[column] for column in columns[:-1]) + (record.get("source_attributes", {}),)
        if incoming != previous:
            changed.append(incoming)

    missing_mail = len(existing_mail)
    if missing_blocks or missing_mail or removed_tasks:
        if confirmed_hash != content_hash:
            LOG.warning(
                "source_removal_requires_confirmation run_id=%s blocks=%d mail=%d tasks=%d confirmation=%s",
                run_id, missing_blocks, missing_mail, len(removed_tasks), content_hash,
            )
            raise IngestError("source_removal_requires_confirmation")
        LOG.info("source_removal_confirmed run_id=%s blocks=%d mail=%d tasks=%d",
                 run_id, missing_blocks, missing_mail, len(removed_tasks))
    return MailDelta(changed, [row[0] for row in existing_mail.values()]), removed_tasks


def json_value(value: Any) -> Json:
    if isinstance(value, date):
        value = value.isoformat()
    return Json(value, dumps=lambda item: json.dumps(item, ensure_ascii=False))


def update_source_state(
    cursor: psycopg2.extensions.cursor,
    source_key: str,
    content_hash: str,
    layout_hash: str,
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
                  OR (SELECT source_layout_hash FROM source_ingest_run
                      WHERE run_id = source_state.last_run_id) IS DISTINCT FROM %s
                THEN EXCLUDED.last_change_observed_at
                ELSE source_state.last_change_observed_at
            END,
            content_hash = EXCLUDED.content_hash,
            last_success_at = EXCLUDED.last_success_at,
            last_run_id = EXCLUDED.last_run_id
        """,
        (source_key, content_hash, source_modified_at, now, now, str(run_id), layout_hash),
    )


def update_range(
    cursor: psycopg2.extensions.cursor,
    spec: RangeSpec,
    values: Any,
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
            values_json = CASE
                WHEN source_range_current.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                THEN EXCLUDED.values_json
                ELSE source_range_current.values_json
            END,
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
            json_value(values),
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
        """
        SELECT source_hash, source_sheet, title, topic_status, short_status,
               basis, description, as_of_date
        FROM object_current WHERE object_id = %s FOR UPDATE
        """,
        (item["object_id"],),
    )
    previous = cursor.fetchone()
    if previous and previous[:2] == (item["source_hash"], item["source_sheet"]):
        return
    fields = ["title", "topic_status", "short_status", "basis", "description", "as_of_date"]
    current_values = [item[field] for field in fields]
    if previous:
        for field, before, after in zip(fields, previous[2:], current_values):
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
             as_of_date, source_key, source_sheet, source_hash, raw_rows, source_attributes, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
            source_attributes = EXCLUDED.source_attributes,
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
            json_value(item["raw_rows"]),
            json_value(item.get("source_attributes", {})),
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
    execute_values(
        cursor,
        """
        INSERT INTO status_block_current
            (object_id, block_key, label, value, position, raw_row, source_attributes, updated_at)
        VALUES %s
        """,
        [
            (item["object_id"], block["block_key"], block["label"], block["value"],
             block["position"], json_value(block["raw_row"]), json_value(block.get("source_attributes", {})), now)
            for block in item["blocks"]
        ],
    )


def apply_mail_delta(cursor: psycopg2.extensions.cursor, delta: MailDelta, now: datetime) -> None:
    if delta.removed_ids:
        cursor.execute("DELETE FROM mail_current WHERE mail_id = ANY(%s)", (delta.removed_ids,))
    if not delta.changed:
        return
    execute_values(
        cursor,
        """
        INSERT INTO mail_current
            (mail_id, object_id, direction, number, mail_date, sender, recipient,
             content, control_deadline, status_comment, source_section, position, source_attributes, updated_at)
        VALUES %s
        ON CONFLICT (mail_id) DO UPDATE SET
            object_id = EXCLUDED.object_id,
            direction = EXCLUDED.direction,
            number = EXCLUDED.number,
            mail_date = EXCLUDED.mail_date,
            sender = EXCLUDED.sender,
            recipient = EXCLUDED.recipient,
            content = EXCLUDED.content,
            control_deadline = EXCLUDED.control_deadline,
            status_comment = EXCLUDED.status_comment,
            source_section = EXCLUDED.source_section,
            position = EXCLUDED.position,
            source_attributes = EXCLUDED.source_attributes,
            updated_at = EXCLUDED.updated_at
        """,
        [(*row[:-1], json_value(row[-1]), now) for row in delta.changed],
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
            mode = format_name(layout)
            with conn:
                with conn.cursor() as cursor:
                    assert_compatible(cursor, mode)
            specs = range_specs(layout)
            values, objects, mail_records, tasks, modified_times = load_source(SheetsReader(), layout, specs)
            now = datetime.now(timezone.utc)
            source_hashes = {
                source_key: canonical_hash(
                    {spec.key: values[spec.key] for spec in specs if spec.source_key == source_key}
                )
                for source_key in {spec.source_key for spec in specs}
            }
            if mode == "mtp-v2":
                source_hashes = {key: canonical_hash([specs[0].spreadsheet_id, value])
                                 for key, value in source_hashes.items()}
            layout_hash = canonical_hash(layout)
            overall_hash = canonical_hash({
                "layout": layout_hash,
                "sources": source_hashes,
                "books": {spec.source_key: spec.spreadsheet_id for spec in specs},
            })
            with conn:
                with conn.cursor() as cursor:
                    mail_delta, removed_tasks = validate_replacement(
                        cursor, objects, mail_records, tasks, mode, overall_hash, confirmed_hash, run_id
                    )
                    for source_key, source_hash in source_hashes.items():
                        update_source_state(
                            cursor,
                            source_key,
                            source_hash,
                            layout_hash,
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
                    apply_mail_delta(cursor, mail_delta, now)
                    if mode == "mtp-v2":
                        apply_tasks(cursor, tasks, removed_tasks)
                    cursor.execute(
                        """
                        UPDATE source_ingest_run
                        SET completed_at = %s, status = 'succeeded', range_count = %s,
                            object_count = %s, content_hash = %s, error_code = NULL,
                            source_layout_hash = %s, source_format = %s
                        WHERE run_id = %s
                        """,
                        (now, len(specs), len(objects), overall_hash, layout_hash, mode, str(run_id)),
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
