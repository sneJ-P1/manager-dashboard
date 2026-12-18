from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import psycopg2


class ReportError(Exception):
    def __init__(self, code: str, *, delivery_uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.delivery_uncertain = delivery_uncertain


@dataclass
class ReportData:
    report_week: date
    as_of_date: date | None
    revision: int
    published_at: datetime
    objects: list[dict[str, Any]]
    blocks: dict[str, list[dict[str, Any]]]
    previous_week: date | None
    previous_objects: dict[str, dict[str, Any]]
    previous_blocks: dict[str, list[dict[str, Any]]]


def db_connect() -> psycopg2.extensions.connection:
    password = os.environ.get("DASHBOARD_DB_PASSWORD", "").strip()
    if not password:
        raise ReportError("report_database_config_missing")
    try:
        return psycopg2.connect(
            host=os.environ.get("DASHBOARD_DB_HOST", "postgres"),
            port=int(os.environ.get("DASHBOARD_DB_PORT", "5432")),
            dbname=os.environ.get("DASHBOARD_DB_NAME", "dashboard_data"),
            user=os.environ.get("DASHBOARD_DB_USER", "dashboard_report"),
            password=password,
            connect_timeout=10,
            application_name="manager-dashboard-report",
        )
    except (psycopg2.Error, ValueError) as exc:
        raise ReportError("report_database_unavailable") from exc


def _rows_for_week(
    cursor: psycopg2.extensions.cursor, week: date
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    cursor.execute(
        """
        SELECT object_id, title, topic_status, short_status, basis,
               description, as_of_date, source_attributes
        FROM v_object_by_week
        WHERE report_week = %s
        ORDER BY title, object_id
        """,
        (week,),
    )
    columns = [item.name for item in cursor.description]
    objects = [dict(zip(columns, row)) for row in cursor.fetchall()]
    cursor.execute(
        """
        SELECT object_id, block_key, label, value, position
        FROM v_status_block_by_week
        WHERE report_week = %s
          AND value IS NOT NULL
          AND btrim(value) <> ''
          AND upper(btrim(value)) NOT IN ('N/A', 'NA')
        ORDER BY title, position, block_key
        """,
        (week,),
    )
    blocks: dict[str, list[dict[str, Any]]] = {}
    for object_id, block_key, label, value, position in cursor.fetchall():
        blocks.setdefault(object_id, []).append(
            {"block_key": block_key, "label": label, "value": value, "position": position}
        )
    return objects, blocks


def load_report_data(report_week: date | None, *, require_ready: bool = False) -> ReportData:
    conn = db_connect()
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn.cursor() as cursor:
            if require_ready:
                readiness = _read_readiness(cursor)
                validate_readiness(readiness)
                if readiness["Отчётная неделя"] != report_week:
                    raise ReportError("report_week_not_ready")
            if report_week is None:
                cursor.execute(
                    """
                    SELECT report_week, as_of_date, revision, published_at
                    FROM v_published_weeks
                    ORDER BY report_week DESC
                    LIMIT 1
                    """
                )
            else:
                cursor.execute(
                    """
                    SELECT report_week, as_of_date, revision, published_at
                    FROM v_published_weeks
                    WHERE report_week = %s
                    """,
                    (report_week,),
                )
            current = cursor.fetchone()
            if current is None:
                raise ReportError("report_week_not_published")
            selected_week, as_of_date, revision, published_at = current
            objects, blocks = _rows_for_week(cursor, selected_week)
            if not objects:
                raise ReportError("report_snapshot_empty")

            previous_week = selected_week - timedelta(days=7)
            cursor.execute(
                "SELECT 1 FROM v_published_weeks WHERE report_week = %s",
                (previous_week,),
            )
            if cursor.fetchone() is None:
                previous_week = None
                previous_objects: dict[str, dict[str, Any]] = {}
                previous_blocks: dict[str, list[dict[str, Any]]] = {}
            else:
                previous_list, previous_blocks = _rows_for_week(cursor, previous_week)
                previous_objects = {item["object_id"]: item for item in previous_list}
        return ReportData(
            report_week=selected_week,
            as_of_date=as_of_date,
            revision=revision,
            published_at=published_at,
            objects=objects,
            blocks=blocks,
            previous_week=previous_week,
            previous_objects=previous_objects,
            previous_blocks=previous_blocks,
        )
    except ReportError:
        raise
    except psycopg2.Error as exc:
        raise ReportError("report_snapshot_query_failed") from exc
    finally:
        conn.close()


def _read_readiness(cursor: psycopg2.extensions.cursor) -> dict[str, Any]:
    try:
        cursor.execute("""
            SELECT readiness.*, blocker.error_code AS source_validation_error_code
            FROM v_report_readiness AS readiness
            LEFT JOIN v_source_validation_block AS blocker ON true
        """)
    except psycopg2.errors.UndefinedTable as exc:
        raise ReportError("report_readiness_upgrade_required") from exc
    result = cursor.fetchone()
    if result is None:
        raise ReportError("report_readiness_unavailable")
    return dict(zip((column.name for column in cursor.description), result))


def validate_readiness(readiness: dict[str, Any]) -> None:
    if readiness.get("source_validation_error_code"):
        raise ReportError("report_source_validation_failed")
    if not readiness["sources_fresh"]:
        raise ReportError("report_sources_not_fresh")
    if readiness["Изменились после публикации"] > 0:
        raise ReportError("report_data_changed_since_publication")
    if not readiness["snapshot_published"] or not readiness["object_count"]:
        raise ReportError("report_week_not_ready")


def load_report_readiness() -> dict[str, Any]:
    conn = db_connect()
    try:
        with conn.cursor() as cursor:
            return _read_readiness(cursor)
    except psycopg2.Error as exc:
        raise ReportError("report_readiness_unavailable") from exc
    finally:
        conn.close()
