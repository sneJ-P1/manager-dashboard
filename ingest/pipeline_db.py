from __future__ import annotations

import os

import psycopg2


# Polling, publication and rollback serialize writes to the dashboard data.
ADVISORY_LOCK_ID = 78111001


def db_connect() -> psycopg2.extensions.connection:
    host = os.environ.get("DASHBOARD_DB_HOST", "").strip()
    password = os.environ.get("DASHBOARD_DB_PASSWORD", "").strip()
    if not host:
        raise RuntimeError("missing_config_dashboard_db_host")
    if not password:
        raise RuntimeError("missing_config_dashboard_db_password")
    return psycopg2.connect(
        host=host,
        port=int(os.environ.get("DASHBOARD_DB_PORT", "5432")),
        dbname=os.environ.get("DASHBOARD_DB_NAME", "dashboard_data"),
        user=os.environ.get("DASHBOARD_DB_USER", "dashboard_ingest"),
        password=password,
        connect_timeout=5,
        application_name="manager-dashboard-ingest",
    )
