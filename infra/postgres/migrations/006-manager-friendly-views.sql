\set ON_ERROR_STOP on

CREATE OR REPLACE VIEW v_manager_object_current AS
SELECT
    title AS "Проект",
    topic_status AS "Статус темы",
    short_status AS "Краткий статус"
FROM v_object_current;

CREATE OR REPLACE VIEW v_manager_attention_current AS
SELECT
    title AS "Проект",
    short_status AS "Краткий статус"
FROM v_attention_current;

CREATE OR REPLACE VIEW v_manager_status_block_current AS
SELECT
    title AS "Проект",
    label AS "Раздел",
    value AS "Описание"
FROM v_status_block_current
WHERE value IS NOT NULL
  AND btrim(value) <> ''
  AND upper(btrim(value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_published_weeks AS
SELECT
    report_week AS "Отчётная неделя",
    as_of_date AS "Состояние на дату",
    object_count AS "Проектов"
FROM v_published_weeks;

CREATE OR REPLACE VIEW v_manager_object_by_week AS
SELECT
    report_week AS "Отчётная неделя",
    title AS "Проект",
    topic_status AS "Статус темы",
    short_status AS "Краткий статус"
FROM v_object_by_week;

CREATE OR REPLACE VIEW v_manager_status_block_by_week AS
SELECT
    report_week AS "Отчётная неделя",
    title AS "Проект",
    label AS "Раздел",
    value AS "Описание"
FROM v_status_block_by_week
WHERE value IS NOT NULL
  AND btrim(value) <> ''
  AND upper(btrim(value)) NOT IN ('N/A', 'NA');

GRANT SELECT ON
    v_manager_object_current,
    v_manager_attention_current,
    v_manager_status_block_current,
    v_manager_published_weeks,
    v_manager_object_by_week,
    v_manager_status_block_by_week
TO dashboard_reader;
