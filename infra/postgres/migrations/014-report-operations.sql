\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS report_operation_run (
    run_id UUID PRIMARY KEY,
    operation TEXT NOT NULL CHECK (operation IN ('report_preflight', 'report_delivery')),
    status TEXT NOT NULL CHECK (
        status IN ('ready', 'simulated', 'accepted_by_relay', 'failed', 'delivery_unknown')
    ),
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ NOT NULL,
    report_week DATE,
    revision INTEGER,
    error_code TEXT,
    smtp_attempted BOOLEAN NOT NULL DEFAULT FALSE,
    smtp_accepted BOOLEAN,
    message_id TEXT
);

CREATE INDEX IF NOT EXISTS report_operation_run_started_idx
    ON report_operation_run (started_at DESC, run_id DESC);

CREATE OR REPLACE VIEW v_report_readiness AS
WITH current_week AS (
    SELECT date_trunc('week', CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow')::date AS report_week
),
source_status AS (
    SELECT
        count(*) FILTER (WHERE source_key IN ('status', 'mail_register')) AS source_count,
        count(*) FILTER (WHERE source_key IN ('status', 'mail_register') AND is_stale) AS stale_source_count,
        count(*) FILTER (
            WHERE source_key IN ('status', 'mail_register')
              AND published.published_at IS NOT NULL
              AND last_change_observed_at > published.published_at
        ) AS changed_after_publish_count
    FROM v_source_health
    LEFT JOIN (
        SELECT snapshot.published_at
        FROM weekly_snapshot AS snapshot
        JOIN published_snapshot AS pointer
          ON pointer.report_week = snapshot.report_week
         AND pointer.snapshot_id = snapshot.snapshot_id
        JOIN current_week AS week ON week.report_week = snapshot.report_week
    ) AS published ON TRUE
),
published AS (
    SELECT week.report_week, snapshot.as_of_date, snapshot.revision,
           snapshot.object_count, snapshot.published_at
    FROM current_week AS week
    LEFT JOIN v_published_weeks AS snapshot USING (report_week)
)
SELECT
    week.report_week AS "Отчётная неделя",
    source_status.source_count AS "Свежих источников",
    source_status.stale_source_count AS "Устаревших источников",
    source_status.changed_after_publish_count AS "Изменились после публикации",
    (source_status.source_count = 2 AND source_status.stale_source_count = 0) AS sources_fresh,
    (published.revision IS NOT NULL) AS "Срез опубликован",
    published.as_of_date AS "Данные на дату",
    published.revision AS "Ревизия",
    COALESCE(published.object_count, 0) AS "Объектов",
    (published.revision IS NOT NULL) AS snapshot_published,
    COALESCE(published.object_count, 0) AS object_count,
    CASE
        WHEN source_status.source_count <> 2 THEN 'Нет полной проверки источников'
        WHEN source_status.stale_source_count > 0 THEN 'Есть устаревшие источники'
        WHEN published.revision IS NULL THEN 'Срез за неделю не опубликован'
        WHEN published.object_count = 0 THEN 'Опубликован пустой срез'
        WHEN source_status.changed_after_publish_count > 0 THEN 'После публикации изменились данные'
        ELSE 'Готов к отправке'
    END AS "Состояние",
    published.revision AS revision
FROM current_week AS week
CROSS JOIN source_status
LEFT JOIN published ON published.report_week = week.report_week;

CREATE OR REPLACE VIEW v_report_operation_log AS
SELECT
    run_id,
    operation,
    status,
    started_at,
    completed_at,
    report_week,
    revision,
    error_code,
    smtp_attempted,
    smtp_accepted,
    message_id,
    to_char(started_at AT TIME ZONE 'Europe/Moscow', 'YYYY-MM-DD') AS started_on
FROM report_operation_run;

GRANT INSERT ON report_operation_run TO dashboard_report;
GRANT SELECT ON v_report_readiness, v_report_operation_log TO dashboard_reader;
GRANT SELECT ON v_report_readiness TO dashboard_report;

COMMIT;
