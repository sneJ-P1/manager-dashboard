\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE dashboard_app;

-- Use the accepted run referenced by source_state, not a publish or failed attempt.
-- A later timeout, rate limit or lock miss cannot clear a known rejected import.
CREATE INDEX IF NOT EXISTS source_ingest_failed_poll_idx
    ON source_ingest_run (completed_at DESC, run_id DESC)
    WHERE run_type = 'poll' AND status = 'failed';

CREATE OR REPLACE VIEW v_source_validation_block AS
WITH accepted AS (
    SELECT max(run.completed_at) AS completed_at
    FROM source_state AS state
    JOIN source_ingest_run AS run ON run.run_id = state.last_run_id
    WHERE state.source_key IN ('status', 'mail_register')
      AND run.run_type = 'poll' AND run.status = 'succeeded'
)
SELECT attempt.run_id, attempt.completed_at, attempt.error_code
FROM source_ingest_run AS attempt CROSS JOIN accepted
WHERE attempt.run_type = 'poll' AND attempt.status = 'failed'
  AND attempt.completed_at > COALESCE(accepted.completed_at, '-infinity'::timestamptz)
  AND (
    -- The v2 parser reserves its prefix for source-content rejections;
    -- transport failures still use the common Google codes.
    starts_with(attempt.error_code, 'mtp_')
    OR attempt.error_code IN (
      'source_layout_invalid', 'source_format_invalid', 'source_format_migration_required',
      'google_http_400', 'google_http_401', 'google_http_403', 'google_http_404', 'google_http_410',
      'google_invalid_json', 'google_invalid_response', 'google_invalid_values', 'google_cell_error',
      'google_response_out_of_range', 'google_invalid_row',
      'invalid_explicit_as_of_date', 'missing_object_title', 'missing_required_status_fields',
      'status_block_label_invalid', 'status_card_incomplete',
      'mail_register_header_mismatch', 'mail_section_incomplete', 'mail_date_missing', 'mail_invalid_date',
      'mail_object_title_ambiguous', 'mail_direction_invalid', 'mail_required_field_missing',
      'mail_object_not_found', 'mail_number_duplicate', 'existing_mail_identity_ambiguous',
      'source_object_missing', 'source_removal_requires_confirmation'
    )
  )
ORDER BY attempt.completed_at DESC, attempt.run_id DESC
LIMIT 1;

GRANT SELECT ON v_source_validation_block TO dashboard_ingest, dashboard_report;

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
    (sources.fresh_count = 2 AND blocker.run_id IS NULL) AS sources_fresh,
    (verified.revision IS NOT NULL) AS "Срез опубликован",
    verified.as_of_date AS "Данные на дату",
    verified.revision AS "Ревизия",
    COALESCE(verified.object_count, 0) AS "Объектов",
    (verified.revision IS NOT NULL) AS snapshot_published,
    COALESCE(verified.object_count, 0) AS object_count,
    CASE
        WHEN blocker.run_id IS NOT NULL THEN 'Опрос отклонён: исправьте источник и повторите загрузку'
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
) AS sources
LEFT JOIN v_source_validation_block AS blocker ON true;

COMMIT;
