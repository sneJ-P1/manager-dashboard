from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone

import psycopg2

from pipeline_db import ADVISORY_LOCK_ID, db_connect
from sheets_source import IngestError, canonical_hash
from source import assert_compatible, format_name, range_specs, read_layout
from tasks import SQL_COLUMNS


LOG = logging.getLogger("dashboard_ingest")


def _hash_rows(cursor: psycopg2.extensions.cursor) -> list[dict]:
    # Preserve the v1 fingerprint (column names, sort order and ISO dates).
    columns = [column.name for column in cursor.description]
    return [
        {key: value.isoformat() if isinstance(value, date) else value
         for key, value in zip(columns, row)}
        for row in cursor
    ]


def _snapshot_hash(cursor: psycopg2.extensions.cursor, expected_ids: set[str], mode: str) -> tuple[str, int]:
    attrs = ", source_attributes" if mode == "mtp-v2" else ""
    cursor.execute(
        f"""
        SELECT object_id, title, topic_status, short_status, basis,
               description, as_of_date, source_key, source_sheet{attrs}
        FROM object_current ORDER BY object_id
        """
    )
    objects = _hash_rows(cursor)
    if {item["object_id"] for item in objects} != expected_ids:
        raise IngestError("snapshot_objects_incomplete")

    cursor.execute(
        f"""
        SELECT object_id, block_key, label, value, position{attrs}
        FROM status_block_current ORDER BY object_id, position, block_key
        """
    )
    blocks = _hash_rows(cursor)
    if mode == "legacy" and {block["object_id"] for block in blocks} != expected_ids:
        raise IngestError("snapshot_status_blocks_empty")

    cursor.execute(
        f"""
        SELECT mail_id, object_id, direction, number, mail_date, sender,
               recipient, content, control_deadline, status_comment, source_section, position{attrs}
        FROM mail_current ORDER BY object_id, mail_date, position, mail_id
        """
    )
    content = {"objects": objects, "status_blocks": blocks, "mail": _hash_rows(cursor)}
    if mode == "mtp-v2":
        cursor.execute(f"SELECT {SQL_COLUMNS} FROM task_current ORDER BY task_id")
        content["tasks"] = _hash_rows(cursor)
        content["source_format"] = mode
    return canonical_hash(content), len(blocks)


def _copy_snapshot(cursor: psycopg2.extensions.cursor, snapshot_id: str, mode: str) -> None:
    # Each table is copied inside PostgreSQL from the same snapshot used for hashing.
    cursor.execute(
        """
        INSERT INTO weekly_object_snapshot
            (snapshot_id, object_id, title, topic_status, short_status, basis, description,
             as_of_date, source_key, source_sheet, source_hash, source_attributes)
        SELECT %s, object_id, title, topic_status, short_status, basis, description,
               as_of_date, source_key, source_sheet, source_hash, source_attributes
        FROM object_current
        """,
        (snapshot_id,),
    )
    cursor.execute(
        """
        INSERT INTO weekly_status_block_snapshot
            (snapshot_id, object_id, block_key, label, value, position, source_attributes)
        SELECT %s, object_id, block_key, label, value, position, source_attributes FROM status_block_current
        """,
        (snapshot_id,),
    )
    cursor.execute(
        """
        INSERT INTO weekly_mail_snapshot
            (snapshot_id, mail_id, object_id, direction, number, mail_date, sender,
             recipient, content, control_deadline, status_comment, source_section, position, source_attributes)
        SELECT %s, mail_id, object_id, direction, number, mail_date, sender,
               recipient, content, control_deadline, status_comment, source_section, position, source_attributes
        FROM mail_current
        """,
        (snapshot_id,),
    )
    if mode == "mtp-v2":
        cursor.execute(
            f"""INSERT INTO weekly_task_snapshot (snapshot_id, {SQL_COLUMNS})
                SELECT %s, {SQL_COLUMNS} FROM task_current""",
            (snapshot_id,),
        )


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
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                try:
                    cursor.execute("SELECT EXISTS (SELECT 1 FROM v_source_validation_block)")
                except psycopg2.errors.UndefinedTable as exc:
                    raise IngestError("snapshot_source_gate_upgrade_required") from exc
                if cursor.fetchone()[0]:
                    raise IngestError("snapshot_source_validation_failed")
                layout = read_layout()
                mode = format_name(layout)
                assert_compatible(cursor, mode)
                layout_hash = canonical_hash(layout)
                specs = range_specs(layout)
                expected_source_keys = {spec.source_key for spec in specs}
                expected_range_keys = {spec.key for spec in specs}

                cursor.execute(
                    """
                    SELECT source_key, last_success_at,
                           last_success_at > CURRENT_TIMESTAMP - INTERVAL '30 minutes',
                           run.source_layout_hash, run.run_id
                    FROM source_state AS state
                    JOIN source_ingest_run AS run ON run.run_id = state.last_run_id
                    WHERE run.run_type = 'poll' AND run.status = 'succeeded'
                    ORDER BY source_key
                    """
                )
                source_rows = cursor.fetchall()
                if ({row[0] for row in source_rows} != expected_source_keys
                        or len({row[4] for row in source_rows}) != 1):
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

                if mode == "mtp-v2":
                    cursor.execute("SELECT values_json FROM source_range_current WHERE range_key = 'status.mtp_objects'")
                    expected_object_ids = {item["object_id"] for item in cursor.fetchone()[0]}
                else:
                    expected_object_ids = {item["id"] for item in layout["objects"]}
                if not expected_object_ids:
                    raise IngestError("snapshot_objects_incomplete")
                content_hash, block_count = _snapshot_hash(cursor, expected_object_ids, mode)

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
                             published_at, content_hash, created_from_run_id, source_format)
                        VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP, %s, %s, %s)
                        """,
                        (str(snapshot_id), report_week, revision, as_of_date, content_hash, str(run_id), mode),
                    )
                    _copy_snapshot(cursor, str(snapshot_id), mode)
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
                        publication_revision = %s, source_format = %s
                    WHERE run_id = %s
                    """,
                    (len(expected_range_keys), len(expected_object_ids), content_hash, revision, mode, str(run_id)),
                )

        LOG.info(
            "publish_succeeded run_id=%s week=%s revision=%s snapshot_id=%s objects=%s blocks=%s created=%s",
            run_id,
            report_week.isoformat(),
            revision,
            snapshot_id,
            len(expected_object_ids),
            block_count,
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
