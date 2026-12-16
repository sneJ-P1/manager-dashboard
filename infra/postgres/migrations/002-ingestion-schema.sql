\set ON_ERROR_STOP on

CREATE TABLE IF NOT EXISTS source_ingest_run (
    run_id UUID PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    range_count INTEGER NOT NULL DEFAULT 0,
    object_count INTEGER NOT NULL DEFAULT 0,
    content_hash CHAR(64),
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS source_ingest_run_started_idx
    ON source_ingest_run (started_at DESC);

CREATE TABLE IF NOT EXISTS source_state (
    source_key TEXT PRIMARY KEY,
    content_hash CHAR(64) NOT NULL,
    last_success_at TIMESTAMPTZ NOT NULL,
    last_change_observed_at TIMESTAMPTZ NOT NULL,
    last_run_id UUID NOT NULL REFERENCES source_ingest_run(run_id)
);

CREATE TABLE IF NOT EXISTS source_range_current (
    range_key TEXT PRIMARY KEY,
    source_key TEXT NOT NULL REFERENCES source_state(source_key),
    spreadsheet_id TEXT NOT NULL,
    range_a1 TEXT NOT NULL,
    values_json JSONB NOT NULL,
    content_hash CHAR(64) NOT NULL,
    last_checked_at TIMESTAMPTZ NOT NULL,
    last_changed_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS object_current (
    object_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    topic_status TEXT,
    short_status TEXT,
    basis TEXT,
    description TEXT,
    as_of_date DATE,
    source_key TEXT NOT NULL REFERENCES source_state(source_key),
    source_sheet TEXT NOT NULL,
    source_hash CHAR(64) NOT NULL,
    raw_rows JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS status_block_current (
    object_id TEXT NOT NULL REFERENCES object_current(object_id) ON DELETE CASCADE,
    block_key TEXT NOT NULL,
    label TEXT,
    value TEXT,
    position INTEGER NOT NULL,
    raw_row JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (object_id, block_key)
);

CREATE TABLE IF NOT EXISTS change_event (
    event_id BIGSERIAL PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES source_ingest_run(run_id),
    object_id TEXT NOT NULL REFERENCES object_current(object_id),
    entity_type TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    field_key TEXT NOT NULL,
    previous_value JSONB,
    new_value JSONB,
    detected_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS change_event_object_time_idx
    ON change_event (object_id, detected_at DESC, event_id DESC);

CREATE OR REPLACE VIEW v_source_health AS
SELECT
    source_key,
    last_success_at AS last_checked_at,
    last_change_observed_at,
    content_hash,
    (CURRENT_TIMESTAMP - last_success_at > INTERVAL '30 minutes') AS is_stale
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
    (CURRENT_TIMESTAMP - s.last_success_at > INTERVAL '30 minutes') AS source_is_stale
FROM object_current AS o
JOIN source_state AS s USING (source_key);

CREATE OR REPLACE VIEW v_status_block_current AS
SELECT
    b.object_id,
    o.title,
    b.block_key,
    b.label,
    b.value,
    b.position
FROM status_block_current AS b
JOIN object_current AS o USING (object_id);

CREATE OR REPLACE VIEW v_ingest_log AS
SELECT run_id, started_at, completed_at, status, range_count,
       object_count, content_hash, error_code
FROM source_ingest_run;

GRANT SELECT ON v_source_health, v_object_current, v_status_block_current, v_ingest_log
    TO dashboard_reader;
