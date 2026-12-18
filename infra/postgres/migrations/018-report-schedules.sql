\set ON_ERROR_STOP on

BEGIN;
SET LOCAL ROLE dashboard_app;

-- One claim per job and slot. It survives failures after SMTP acceptance.
CREATE TABLE IF NOT EXISTS report_schedule_slot (
    schedule_id TEXT NOT NULL,
    scheduled_for TIMESTAMPTZ NOT NULL,
    report_week DATE NOT NULL,
    revision INTEGER NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (schedule_id, scheduled_for)
);

ALTER TABLE report_operation_run
    ADD COLUMN IF NOT EXISTS schedule_id TEXT,
    ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS recipient_index INTEGER;

CREATE OR REPLACE VIEW v_report_operation_log AS
SELECT
    run_id, operation, status, started_at, completed_at, report_week, revision,
    error_code, smtp_attempted, smtp_accepted, message_id,
    to_char(started_at AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD') AS started_on,
    schedule_id, scheduled_for, recipient_index
FROM report_operation_run;

GRANT INSERT ON report_schedule_slot TO dashboard_report;
GRANT SELECT (schedule_id, scheduled_for) ON report_schedule_slot TO dashboard_report;
COMMIT;
