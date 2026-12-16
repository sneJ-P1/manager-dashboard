"""Resolve a configured workbook contract without changing the legacy default."""
from __future__ import annotations

import os

import mtp_source
import sheets_source
from sheets_source import IngestError, SheetsReader


def read_layout() -> dict:
    mode = os.environ.get("SOURCE_FORMAT", "legacy").strip()
    if mode == "legacy":
        return sheets_source.read_layout()
    if mode == "mtp-v2":
        return {"source_format": mode, "workbook_version": mtp_source.VERSION}
    raise IngestError("source_format_invalid")


def format_name(layout: dict) -> str:
    return "mtp-v2" if layout == {"source_format": "mtp-v2", "workbook_version": mtp_source.VERSION} else "legacy"


def range_specs(layout: dict) -> list:
    if format_name(layout) == "mtp-v2":
        return mtp_source.range_specs()
    return sheets_source.range_specs(layout)


def load_source(reader: SheetsReader, layout: dict, specs: list) -> tuple:
    if format_name(layout) == "mtp-v2":
        return mtp_source.read_source(reader, specs)
    values, objects, mail, metadata = sheets_source.load_source(reader, layout, specs)
    return values, objects, mail, [], metadata


def assert_compatible(cursor, mode: str) -> None:
    cursor.execute("""
        SELECT run.source_format
        FROM source_state AS state JOIN source_ingest_run AS run ON run.run_id = state.last_run_id
        UNION
        SELECT source_format FROM weekly_snapshot
    """)
    if any(row[0] != mode for row in cursor):
        raise IngestError("source_format_migration_required")


def check_source() -> int:
    try:
        layout = read_layout()
        specs = range_specs(layout)
        _, objects, mail, tasks, _ = load_source(SheetsReader(), layout, specs)
    except IngestError as exc:
        location = getattr(exc, "location", None)
        print(f"source_check status=failed error_code={exc.code}" + (f" location={location}" if location else ""))
        return 1
    except Exception as exc:
        print(f"source_check status=failed error_code={type(exc).__name__.lower()}")
        return 1
    print(
        f"source_check status=ready format={format_name(layout)} objects={len(objects)} "
        f"mail={len(mail)} tasks={len(tasks)} blocks={sum(len(obj['blocks']) for obj in objects)}"
    )
    return 0
