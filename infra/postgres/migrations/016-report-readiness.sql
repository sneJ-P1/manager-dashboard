\set ON_ERROR_STOP on

BEGIN;
SET LOCAL ROLE dashboard_app;

-- An unchanged republication validates the selected revision without changing
-- its immutable publication time. A rollback is not such a validation.
CREATE INDEX IF NOT EXISTS source_ingest_publish_lookup_idx
    ON source_ingest_run (requested_week, publication_revision, completed_at DESC)
    WHERE run_type = 'publish' AND status = 'succeeded' AND rollback_reason IS NULL;

CREATE OR REPLACE VIEW v_report_readiness AS
WITH published AS (
    SELECT week.report_week, snapshot.as_of_date, snapshot.revision,
           snapshot.object_count, snapshot.published_at
    FROM (
        SELECT date_trunc('week', CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow')::date AS report_week
    ) AS week
    LEFT JOIN v_published_weeks AS snapshot USING (report_week)
),
verified AS (
    SELECT published.*,
           GREATEST(published.published_at, (
               SELECT MAX(run.completed_at)
               FROM source_ingest_run AS run
               WHERE run.run_type = 'publish' AND run.status = 'succeeded'
                 AND run.rollback_reason IS NULL AND run.content_hash IS NOT NULL
                 AND run.requested_week = published.report_week
                 AND run.publication_revision = published.revision
           )) AS verified_at
    FROM published
)
SELECT
    verified.report_week AS "Отчётная неделя",
    sources.fresh_count AS "Свежих источников",
    sources.stale_count AS "Устаревших источников",
    sources.changed_count AS "Изменились после публикации",
    (sources.fresh_count = 2) AS sources_fresh,
    (verified.revision IS NOT NULL) AS "Срез опубликован",
    verified.as_of_date AS "Данные на дату",
    verified.revision AS "Ревизия",
    COALESCE(verified.object_count, 0) AS "Объектов",
    (verified.revision IS NOT NULL) AS snapshot_published,
    COALESCE(verified.object_count, 0) AS object_count,
    CASE
        WHEN sources.fresh_count + sources.stale_count <> 2 THEN 'Нет полной проверки источников'
        WHEN sources.stale_count > 0 THEN 'Есть устаревшие источники'
        WHEN verified.revision IS NULL THEN 'Срез за неделю не опубликован'
        WHEN verified.object_count = 0 THEN 'Опубликован пустой срез'
        WHEN sources.changed_count > 0 THEN 'После публикации изменились данные'
        ELSE 'Готов к отправке'
    END AS "Состояние",
    verified.revision AS revision
FROM verified
CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE NOT is_stale) AS fresh_count,
           count(*) FILTER (WHERE is_stale) AS stale_count,
           count(*) FILTER (WHERE last_change_observed_at > verified.verified_at) AS changed_count
    FROM v_source_health
    WHERE source_key IN ('status', 'mail_register')
) AS sources;

COMMIT;
