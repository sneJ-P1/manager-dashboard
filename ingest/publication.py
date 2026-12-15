from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone

import psycopg2

from pipeline_db import ADVISORY_LOCK_ID, db_connect
from sheets_source import IngestError, canonical_hash, range_specs, read_layout


LOG = logging.getLogger("dashboard_ingest")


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
