\set ON_ERROR_STOP on
\set report_password ''
\getenv report_password DASHBOARD_REPORT_PASSWORD

BEGIN;

SELECT 'CREATE ROLE dashboard_report NOLOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dashboard_report')
\gexec
SELECT format('ALTER ROLE dashboard_report LOGIN PASSWORD %L', :'report_password')
WHERE length(:'report_password') > 0
\gexec

GRANT CONNECT ON DATABASE dashboard_data TO dashboard_report;
GRANT USAGE ON SCHEMA public TO dashboard_report;
GRANT SELECT ON v_published_weeks, v_object_by_week, v_status_block_by_week
    TO dashboard_report;

ALTER TABLE source_ingest_run ADD COLUMN IF NOT EXISTS publication_revision INTEGER;
ALTER TABLE source_ingest_run ADD COLUMN IF NOT EXISTS rollback_reason TEXT;
ALTER TABLE source_ingest_run ADD COLUMN IF NOT EXISTS source_layout_hash CHAR(64);

CREATE OR REPLACE VIEW v_ingest_log AS
SELECT run_id, started_at, completed_at, status, range_count,
       object_count, content_hash, error_code, run_type, requested_week,
       publication_revision, rollback_reason,
       to_char(started_at AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD') AS started_on
FROM source_ingest_run;

COMMIT;
