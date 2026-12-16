#!/bin/sh
set -eu

psql -X -v ON_ERROR_STOP=1 -U postgres -d dashboard_data <<'SQL'
DO $$
BEGIN
    IF to_regclass('public.report_operation_run') IS NULL
       OR to_regclass('public.v_report_readiness') IS NULL
       OR to_regclass('public.v_report_operation_log') IS NULL THEN
        RAISE EXCEPTION 'clean_install_missing_report_schema';
    END IF;
    IF NOT has_table_privilege('dashboard_app', 'report_operation_run', 'SELECT') THEN
        RAISE EXCEPTION 'dashboard_backup_cannot_read_report_log';
    END IF;
    IF NOT has_table_privilege('dashboard_reader', 'v_report_readiness', 'SELECT')
       OR NOT has_table_privilege('dashboard_reader', 'v_report_operation_log', 'SELECT')
       OR has_table_privilege('dashboard_reader', 'report_operation_run', 'INSERT')
       OR has_table_privilege('dashboard_reader', 'source_ingest_run', 'SELECT') THEN
        RAISE EXCEPTION 'dashboard_reader_privileges_invalid';
    END IF;
    IF NOT has_table_privilege('dashboard_report', 'v_report_readiness', 'SELECT')
       OR NOT has_table_privilege('dashboard_report', 'report_operation_run', 'INSERT')
       OR has_table_privilege('dashboard_report', 'source_ingest_run', 'SELECT')
       OR has_table_privilege('dashboard_report', 'report_operation_run', 'UPDATE') THEN
        RAISE EXCEPTION 'dashboard_report_privileges_invalid';
    END IF;
    IF NOT has_table_privilege('dashboard_ingest', 'source_state', 'INSERT')
       OR NOT has_table_privilege('dashboard_ingest', 'source_state', 'UPDATE')
       OR has_table_privilege('dashboard_ingest', 'report_operation_run', 'INSERT') THEN
        RAISE EXCEPTION 'dashboard_ingest_privileges_invalid';
    END IF;
END
$$;
SQL

psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = 'dashboard_ci_upgrade' AND pid <> pg_backend_pid();
DROP DATABASE IF EXISTS dashboard_ci_upgrade;
CREATE DATABASE dashboard_ci_upgrade OWNER dashboard_app;
SQL

sed 's/dashboard_data/dashboard_ci_upgrade/g' /migrations/001-runtime-roles.sql \
    | psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres

{
    printf '%s\n' 'SET ROLE dashboard_app;'
    for migration in /migrations/00[2-9]-*.sql /migrations/01[0-2]-*.sql; do
        printf '\\i %s\n' "$migration"
    done
    printf '%s\n' 'RESET ROLE;'
    sed 's/dashboard_data/dashboard_ci_upgrade/g' /migrations/013-reliable-publication.sql
    printf '%s\n' '\i /migrations/014-report-operations.sql'
    printf '%s\n' '\i /migrations/014-report-operations.sql'
    printf '%s\n' '\i /migrations/015-report-backup-ownership.sql'
} | psql -X -v ON_ERROR_STOP=1 -U postgres -d dashboard_ci_upgrade

psql -X -v ON_ERROR_STOP=1 -U postgres -d dashboard_ci_upgrade <<'SQL'
DO $$
BEGIN
    IF to_regclass('public.report_operation_run') IS NULL
       OR to_regclass('public.v_report_readiness') IS NULL
       OR to_regclass('public.v_report_operation_log') IS NULL THEN
        RAISE EXCEPTION 'upgrade_013_to_014_missing_report_schema';
    END IF;
    IF NOT has_table_privilege('dashboard_app', 'report_operation_run', 'SELECT') THEN
        RAISE EXCEPTION 'dashboard_backup_cannot_read_report_log';
    END IF;
    IF NOT has_table_privilege('dashboard_reader', 'v_report_readiness', 'SELECT')
       OR NOT has_table_privilege('dashboard_reader', 'v_report_operation_log', 'SELECT')
       OR has_table_privilege('dashboard_reader', 'report_operation_run', 'INSERT')
       OR has_table_privilege('dashboard_reader', 'source_ingest_run', 'SELECT') THEN
        RAISE EXCEPTION 'upgrade_dashboard_reader_privileges_invalid';
    END IF;
    IF NOT has_table_privilege('dashboard_report', 'v_report_readiness', 'SELECT')
       OR NOT has_table_privilege('dashboard_report', 'report_operation_run', 'INSERT')
       OR has_table_privilege('dashboard_report', 'source_ingest_run', 'SELECT')
       OR has_table_privilege('dashboard_report', 'report_operation_run', 'UPDATE') THEN
        RAISE EXCEPTION 'upgrade_dashboard_report_privileges_invalid';
    END IF;
END
$$;
SQL

printf '%s\n' 'PostgreSQL clean install, migration 013→015, idempotency, and role grants passed.'
