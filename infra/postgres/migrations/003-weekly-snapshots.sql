\set ON_ERROR_STOP on

ALTER TABLE source_ingest_run
    ADD COLUMN IF NOT EXISTS run_type TEXT NOT NULL DEFAULT 'poll';
ALTER TABLE source_ingest_run
    ADD COLUMN IF NOT EXISTS requested_week DATE;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'source_ingest_run_run_type_check'
          AND conrelid = 'source_ingest_run'::regclass
    ) THEN
        ALTER TABLE source_ingest_run
            ADD CONSTRAINT source_ingest_run_run_type_check
            CHECK (run_type IN ('poll', 'publish'));
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS weekly_snapshot (
    snapshot_id UUID PRIMARY KEY,
    report_week DATE NOT NULL
        CHECK (EXTRACT(ISODOW FROM report_week) = 1),
    revision INTEGER NOT NULL CHECK (revision > 0),
    as_of_date DATE NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    content_hash CHAR(64) NOT NULL,
    created_from_run_id UUID NOT NULL REFERENCES source_ingest_run(run_id),
    UNIQUE (report_week, revision),
    UNIQUE (report_week, snapshot_id)
);

CREATE TABLE IF NOT EXISTS published_snapshot (
    report_week DATE PRIMARY KEY,
    snapshot_id UUID NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (report_week, snapshot_id)
        REFERENCES weekly_snapshot (report_week, snapshot_id)
);

CREATE TABLE IF NOT EXISTS weekly_object_snapshot (
    snapshot_id UUID NOT NULL REFERENCES weekly_snapshot(snapshot_id) ON DELETE CASCADE,
    object_id TEXT NOT NULL,
    title TEXT NOT NULL,
    topic_status TEXT,
    short_status TEXT,
    basis TEXT,
    description TEXT,
    as_of_date DATE,
    source_key TEXT NOT NULL,
    source_sheet TEXT NOT NULL,
    source_hash CHAR(64) NOT NULL,
    PRIMARY KEY (snapshot_id, object_id)
);

CREATE TABLE IF NOT EXISTS weekly_status_block_snapshot (
    snapshot_id UUID NOT NULL,
    object_id TEXT NOT NULL,
    block_key TEXT NOT NULL,
    label TEXT,
    value TEXT,
    position INTEGER NOT NULL,
    PRIMARY KEY (snapshot_id, object_id, block_key),
    FOREIGN KEY (snapshot_id, object_id)
        REFERENCES weekly_object_snapshot (snapshot_id, object_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS weekly_snapshot_published_idx
    ON weekly_snapshot (report_week DESC, revision DESC);

CREATE OR REPLACE VIEW v_source_health AS
SELECT
    source_key,
    last_success_at AS last_checked_at,
    last_change_observed_at,
    content_hash,
    (CURRENT_TIMESTAMP - last_success_at >= INTERVAL '30 minutes') AS is_stale,
    CASE
        WHEN CURRENT_TIMESTAMP - last_success_at >= INTERVAL '30 minutes'
        THEN '<a href="/superset/dashboard/portfolio-logs/" target="_blank" rel="noopener noreferrer">Открыть журнал</a>'
        ELSE ''
    END AS problem_link_html
FROM source_state;

CREATE OR REPLACE VIEW v_object_current AS
SELECT
    o.object_id,
    o.title,
    o.topic_status,
    o.short_status,
    o.basis,
    o.description,
    o.as_of_date,
    o.source_sheet,
    s.last_success_at AS source_last_checked_at,
    s.last_change_observed_at AS source_last_change_observed_at,
    (CURRENT_TIMESTAMP - s.last_success_at >= INTERVAL '30 minutes') AS source_is_stale
FROM object_current AS o
JOIN source_state AS s USING (source_key);

CREATE OR REPLACE VIEW v_published_weeks AS
SELECT
    snapshot.report_week,
    snapshot.as_of_date,
    snapshot.revision,
    snapshot.published_at,
    COUNT(DISTINCT object_snapshot.object_id)::INTEGER AS object_count
FROM published_snapshot AS published
JOIN weekly_snapshot AS snapshot
  ON snapshot.report_week = published.report_week
 AND snapshot.snapshot_id = published.snapshot_id
LEFT JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = snapshot.snapshot_id
GROUP BY snapshot.report_week, snapshot.as_of_date, snapshot.revision, snapshot.published_at;

CREATE OR REPLACE VIEW v_object_by_week AS
SELECT
    snapshot.report_week,
    snapshot.as_of_date AS snapshot_as_of_date,
    snapshot.revision,
    snapshot.published_at,
    object_snapshot.object_id,
    object_snapshot.title,
    object_snapshot.topic_status,
    object_snapshot.short_status,
    object_snapshot.basis,
    object_snapshot.description,
    object_snapshot.as_of_date,
    object_snapshot.source_sheet,
    object_snapshot.source_hash
FROM published_snapshot AS published
JOIN weekly_snapshot AS snapshot
  ON snapshot.report_week = published.report_week
 AND snapshot.snapshot_id = published.snapshot_id
JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = snapshot.snapshot_id;

CREATE OR REPLACE VIEW v_status_block_by_week AS
SELECT
    snapshot.report_week,
    snapshot.as_of_date AS snapshot_as_of_date,
    snapshot.revision,
    snapshot.published_at,
    block_snapshot.object_id,
    object_snapshot.title,
    block_snapshot.block_key,
    block_snapshot.label,
    block_snapshot.value,
    block_snapshot.position
FROM published_snapshot AS published
JOIN weekly_snapshot AS snapshot
  ON snapshot.report_week = published.report_week
 AND snapshot.snapshot_id = published.snapshot_id
JOIN weekly_status_block_snapshot AS block_snapshot
  ON block_snapshot.snapshot_id = snapshot.snapshot_id
JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = block_snapshot.snapshot_id
 AND object_snapshot.object_id = block_snapshot.object_id;

CREATE OR REPLACE VIEW v_ingest_log AS
SELECT run_id, started_at, completed_at, status, range_count,
       object_count, content_hash, error_code, run_type, requested_week
FROM source_ingest_run;

GRANT SELECT ON v_published_weeks, v_object_by_week, v_status_block_by_week, v_ingest_log
    TO dashboard_reader;
