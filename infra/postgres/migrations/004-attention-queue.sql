\set ON_ERROR_STOP on

CREATE OR REPLACE VIEW v_attention_current AS
SELECT
    object_id,
    title,
    topic_status,
    short_status,
    as_of_date
FROM v_object_current
WHERE lower(trim(COALESCE(topic_status, ''))) = 'требует внимания';

GRANT SELECT ON v_attention_current TO dashboard_reader;
