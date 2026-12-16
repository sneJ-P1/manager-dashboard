\set ON_ERROR_STOP on

BEGIN;

CREATE OR REPLACE FUNCTION manager_object_detail_link(
    p_object_id TEXT,
    p_title TEXT,
    p_report_week DATE
)
RETURNS TEXT
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    quoted_object_id TEXT;
    quoted_title TEXT;
    filter_state TEXT;
    query_bytes BYTEA;
    encoded_query TEXT := '';
    escaped_title TEXT;
    byte_index INTEGER;
    byte_value INTEGER;
BEGIN
    quoted_object_id := '''' || replace(p_object_id, chr(39), chr(39) || chr(39)) || '''';
    quoted_title := '''' || replace(p_title, chr(39), chr(39) || chr(39)) || '''';

    filter_state :=
        '(NATIVE_FILTER-object:(extraFormData:(filters:!((col:object_id,op:IN,val:!('
        || quoted_object_id
        || ')))),filterState:(label:' || quoted_title
        || ',value:!(' || quoted_object_id
        || ')),id:NATIVE_FILTER-object,ownState:())';

    IF p_report_week IS NOT NULL THEN
        filter_state := filter_state ||
            ',NATIVE_FILTER-report-week:(extraFormData:(filters:!((col:report_week,op:IN,val:!('
            || '''' || p_report_week::TEXT || ''''
            || ')))),filterState:(label:'
            || '''' || to_char(p_report_week, 'DD.MM.YYYY') || ''''
            || ',value:!(' || '''' || p_report_week::TEXT || ''''
            || ')),id:NATIVE_FILTER-report-week,ownState:())';
    END IF;

    filter_state := filter_state || ')';
    query_bytes := convert_to(filter_state, 'UTF8');

    FOR byte_index IN 0 .. octet_length(query_bytes) - 1 LOOP
        byte_value := get_byte(query_bytes, byte_index);
        IF byte_value BETWEEN 48 AND 57
            OR byte_value BETWEEN 65 AND 90
            OR byte_value BETWEEN 97 AND 122
            OR byte_value IN (45, 46, 95, 126) THEN
            encoded_query := encoded_query || chr(byte_value);
        ELSE
            encoded_query := encoded_query || '%' || upper(lpad(to_hex(byte_value), 2, '0'));
        END IF;
    END LOOP;

    escaped_title := replace(
        replace(
            replace(
                replace(
                    replace(p_title, '&', '&amp;'),
                    '<', '&lt;'
                ),
                '>', '&gt;'
            ),
            '"', '&quot;'
        ),
        chr(39), '&#39;'
    );

    RETURN '<a href="/superset/dashboard/object-detail/?native_filters='
        || encoded_query || '">' || escaped_title || '</a>';
END;
$$;

REVOKE ALL ON FUNCTION manager_object_detail_link(TEXT, TEXT, DATE) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION manager_object_detail_link(TEXT, TEXT, DATE) TO dashboard_reader;

CREATE OR REPLACE VIEW v_manager_object_current AS
WITH latest_week AS (
    SELECT max(report_week) AS report_week
    FROM v_published_weeks
)
SELECT
    manager_object_detail_link(object_current.object_id, object_current.title, latest_week.report_week) AS "Название",
    object_current.topic_status AS "Статус",
    object_current.short_status AS "Краткая сводка",
    object_current.title AS "Название для фильтра",
    object_current.object_id
FROM v_object_current AS object_current
CROSS JOIN latest_week;

CREATE OR REPLACE VIEW v_manager_object_by_week AS
SELECT
    object_week.report_week AS "Неделя отчёта",
    manager_object_detail_link(object_week.object_id, object_week.title, object_week.report_week) AS "Название",
    object_week.topic_status AS "Статус",
    object_week.short_status AS "Краткая сводка",
    object_week.title AS "Название для фильтра",
    object_week.object_id
FROM v_object_by_week AS object_week;

CREATE OR REPLACE VIEW v_manager_object_detail_by_week AS
SELECT
    report_week,
    report_week AS "Неделя отчёта",
    object_id,
    title AS "Название",
    topic_status AS "Статус",
    short_status AS "Краткая сводка",
    basis AS "Основание",
    description AS "Краткое описание",
    as_of_date AS "Данные на дату"
FROM v_object_by_week;

CREATE OR REPLACE VIEW v_manager_status_detail_by_week AS
SELECT
    status_block.report_week,
    status_block.object_id,
    status_block.title AS "Название",
    status_block.label AS "Раздел",
    status_block.value AS "Описание",
    status_block.position
FROM v_status_block_by_week AS status_block
WHERE status_block.value IS NOT NULL
  AND btrim(status_block.value) <> ''
  AND upper(btrim(status_block.value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_object_changes_by_week AS
WITH object_pairs AS (
    SELECT current_week.*, previous_week.report_week AS previous_report_week,
           previous_week.topic_status AS previous_topic_status,
           previous_week.short_status AS previous_short_status,
           previous_week.basis AS previous_basis,
           previous_week.description AS previous_description,
           previous_week.as_of_date AS previous_as_of_date
    FROM v_object_by_week AS current_week
    LEFT JOIN v_object_by_week AS previous_week
      ON previous_week.object_id = current_week.object_id
     AND previous_week.report_week = current_week.report_week - 7
),
object_changes AS (
    SELECT
        object_pair.report_week,
        object_pair.object_id,
        object_pair.title,
        field_change.label,
        COALESCE(field_change.new_value, 'Не указано') AS new_value,
        COALESCE(field_change.previous_value, 'Не указано') AS previous_value
    FROM object_pairs AS object_pair
    CROSS JOIN LATERAL (
        VALUES
            ('Статус', object_pair.topic_status, object_pair.previous_topic_status),
            ('Краткая сводка', object_pair.short_status, object_pair.previous_short_status),
            ('Основание', object_pair.basis, object_pair.previous_basis),
            ('Краткое описание', object_pair.description, object_pair.previous_description),
            ('Дата состояния', object_pair.as_of_date::TEXT, object_pair.previous_as_of_date::TEXT)
    ) AS field_change(label, new_value, previous_value)
    WHERE object_pair.previous_report_week IS NOT NULL
      AND field_change.new_value IS DISTINCT FROM field_change.previous_value
),
block_keys AS (
    SELECT current_block.report_week, current_block.object_id, current_block.block_key
    FROM v_status_block_by_week AS current_block
    WHERE EXISTS (
        SELECT 1 FROM v_object_by_week AS previous_object
        WHERE previous_object.object_id = current_block.object_id
          AND previous_object.report_week = current_block.report_week - 7
    )
    UNION
    SELECT current_object.report_week, current_object.object_id, previous_block.block_key
    FROM v_object_by_week AS current_object
    JOIN v_status_block_by_week AS previous_block
      ON previous_block.object_id = current_object.object_id
     AND previous_block.report_week = current_object.report_week - 7
    WHERE NOT EXISTS (
        SELECT 1 FROM v_status_block_by_week AS current_block
        WHERE current_block.object_id = current_object.object_id
          AND current_block.report_week = current_object.report_week
          AND current_block.block_key = previous_block.block_key
    )
),
block_changes AS (
    SELECT
        current_object.report_week,
        current_object.object_id,
        current_object.title,
        COALESCE(current_block.label, previous_block.label, 'Раздел объекта') AS label,
        CASE
            WHEN current_block.block_key IS NULL THEN 'Раздел удалён'
            ELSE COALESCE(NULLIF(current_block.value, ''), 'Не указано')
        END AS new_value,
        COALESCE(NULLIF(previous_block.value, ''), 'Не было') AS previous_value
    FROM block_keys AS block_key
    JOIN v_object_by_week AS current_object
      ON current_object.object_id = block_key.object_id
     AND current_object.report_week = block_key.report_week
    LEFT JOIN v_status_block_by_week AS current_block
      ON current_block.object_id = block_key.object_id
     AND current_block.report_week = block_key.report_week
     AND current_block.block_key = block_key.block_key
    LEFT JOIN v_status_block_by_week AS previous_block
      ON previous_block.object_id = block_key.object_id
     AND previous_block.report_week = block_key.report_week - 7
     AND previous_block.block_key = block_key.block_key
    WHERE current_block.value IS DISTINCT FROM previous_block.value
      AND (current_block.value IS NOT NULL OR previous_block.value IS NOT NULL)
),
changes AS (
    SELECT * FROM object_changes
    UNION ALL
    SELECT * FROM block_changes
),
comparison_state AS (
    SELECT
        current_object.report_week,
        current_object.object_id,
        current_object.title,
        'Сравнение с предыдущей неделей'::TEXT AS label,
        CASE
            WHEN previous_object.report_week IS NULL
                THEN 'Нет опубликованного среза за предыдущую неделю'
            ELSE 'Изменений за неделю нет'
        END AS new_value,
        '—'::TEXT AS previous_value
    FROM v_object_by_week AS current_object
    LEFT JOIN v_object_by_week AS previous_object
      ON previous_object.object_id = current_object.object_id
     AND previous_object.report_week = current_object.report_week - 7
    WHERE NOT EXISTS (
        SELECT 1 FROM changes
        WHERE changes.object_id = current_object.object_id
          AND changes.report_week = current_object.report_week
    )
)
SELECT
    report_week,
    object_id,
    title AS "Название",
    label AS "Признак",
    new_value AS "Новое значение",
    previous_value AS "Предыдущее значение"
FROM changes
UNION ALL
SELECT
    report_week,
    object_id,
    title AS "Название",
    label AS "Признак",
    new_value AS "Новое значение",
    previous_value AS "Предыдущее значение"
FROM comparison_state;

GRANT SELECT ON
    v_manager_object_detail_by_week,
    v_manager_status_detail_by_week,
    v_manager_object_changes_by_week
TO dashboard_reader;

COMMIT;
