\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE dashboard_app;

-- Superset 6.1 applies allow_render_html to the entire chart, not just links.
-- Keep raw text in storage, report views and dedicated filter/export columns.
CREATE OR REPLACE FUNCTION manager_html_text(value TEXT)
RETURNS TEXT
LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE
AS $$
    SELECT replace(replace(replace(replace(replace(
        value, '&', '&amp;'), '<', '&lt;'), '>', '&gt;'), '"', '&quot;'), chr(39), '&#39;')
$$;

REVOKE ALL ON FUNCTION manager_html_text(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION manager_html_text(TEXT) TO dashboard_reader;

-- Superset only decodes entities in cells it detects as HTML. Wrap text that
-- needed escaping in a fixed, non-interactive tag; plain statuses stay exact.
CREATE OR REPLACE FUNCTION manager_html_cell(value TEXT)
RETURNS TEXT
LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE
AS $$
    SELECT CASE WHEN strpos(escaped, '&') > 0 THEN '<span>' || escaped || '</span>' ELSE escaped END
    FROM (SELECT manager_html_text(value) AS escaped) AS text_value
$$;

REVOKE ALL ON FUNCTION manager_html_cell(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION manager_html_cell(TEXT) TO dashboard_reader;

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
    byte_index INTEGER;
    byte_value INTEGER;
BEGIN
    -- Rison escapes both the quote delimiter and the escape character with '!'.
    quoted_object_id := chr(39) || replace(replace(p_object_id, '!', '!!'), chr(39), '!' || chr(39)) || chr(39);
    quoted_title := chr(39) || replace(replace(p_title, '!', '!!'), chr(39), '!' || chr(39)) || chr(39);

    filter_state :=
        '(NATIVE_FILTER-object:(extraFormData:(filters:!((col:object_id,op:IN,val:!('
        || quoted_object_id
        || ')))),filterState:(label:' || quoted_title
        || ',value:!(' || quoted_object_id
        || ')),id:NATIVE_FILTER-object,ownState:())';

    IF p_report_week IS NOT NULL THEN
        filter_state := filter_state ||
            ',NATIVE_FILTER-report-week:(extraFormData:(filters:!((col:report_week,op:IN,val:!('
            || '''' || to_char(p_report_week, 'YYYY-MM-DD') || ''''
            || ')))),filterState:(label:'
            || '''' || to_char(p_report_week, 'DD.MM.YYYY') || ''''
            || ',value:!(' || '''' || to_char(p_report_week, 'YYYY-MM-DD') || ''''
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

    RETURN '<a href="/superset/dashboard/object-detail/?native_filters='
        || encoded_query || '">' || manager_html_text(p_title) || '</a>';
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
    manager_html_cell(object_current.topic_status) AS "Статус",
    manager_html_cell(object_current.short_status) AS "Краткая сводка",
    object_current.title AS "Название для фильтра",
    object_current.object_id,
    manager_html_cell(object_current.source_attributes ->> 'owner') AS "Ответственный",
    manager_html_cell(object_current.source_attributes ->> 'stage') AS "Этап",
    manager_html_cell(object_current.source_attributes ->> 'decision') AS "Нужно решить",
    manager_html_cell(object_current.source_attributes ->> 'risk') AS "Риск"
FROM object_current
CROSS JOIN latest_week
WHERE object_current.source_attributes ->> 'active' IS DISTINCT FROM 'Нет';

CREATE OR REPLACE VIEW v_manager_object_by_week AS
SELECT
    object_week.report_week AS "Неделя отчёта",
    manager_object_detail_link(object_week.object_id, object_week.title, object_week.report_week) AS "Название",
    manager_html_cell(object_week.topic_status) AS "Статус",
    manager_html_cell(object_week.short_status) AS "Краткая сводка",
    object_week.title AS "Название для фильтра",
    object_week.object_id
FROM v_object_by_week AS object_week;

CREATE OR REPLACE VIEW v_manager_attention_current AS
WITH latest_week AS (SELECT max(report_week) AS report_week FROM v_published_weeks)
SELECT manager_object_detail_link(attention.object_id, attention.title, latest_week.report_week) AS "Название",
       manager_html_cell(attention.short_status) AS "Краткая сводка",
       manager_html_cell(attention.topic_status) AS "Статус",
       attention.title AS "Название для фильтра"
FROM v_attention_current AS attention CROSS JOIN latest_week;

CREATE OR REPLACE VIEW v_manager_object_changes AS
WITH change_rows AS (
    SELECT
        event.object_id,
        current_object.title,
        CASE event.entity_type
            WHEN 'object' THEN CASE event.field_key
                WHEN 'title' THEN 'Название'
                WHEN 'topic_status' THEN 'Статус'
                WHEN 'short_status' THEN 'Краткая сводка'
                WHEN 'basis' THEN 'Основание'
                WHEN 'description' THEN 'Краткое описание'
                WHEN 'as_of_date' THEN 'Дата состояния'
                ELSE 'Сведения об объекте'
            END
            WHEN 'status_block' THEN COALESCE(
                current_block.label,
                NULLIF(event.previous_value ->> 0, ''),
                NULLIF(event.new_value ->> 0, ''),
                'Раздел объекта'
            )
            ELSE 'Сведения об объекте'
        END AS "Признак",
        CASE
            WHEN event.entity_type = 'status_block'
                 AND event.new_value = 'null'::jsonb THEN 'Раздел удалён'
            WHEN event.entity_type = 'status_block'
                 AND jsonb_typeof(event.new_value) = 'array'
                THEN COALESCE(NULLIF(event.new_value ->> 1, ''), 'Не заполнено')
            WHEN event.new_value IS NULL OR event.new_value = 'null'::jsonb
                THEN 'Не заполнено'
            WHEN jsonb_typeof(event.new_value) = 'string'
                THEN event.new_value #>> '{}'
            ELSE event.new_value::text
        END AS "Новое значение",
        CASE
            WHEN event.entity_type = 'status_block'
                 AND jsonb_typeof(event.previous_value) = 'array'
                THEN COALESCE(NULLIF(event.previous_value ->> 1, ''), 'Не заполнено')
            WHEN jsonb_typeof(event.previous_value) = 'string'
                THEN event.previous_value #>> '{}'
            ELSE event.previous_value::text
        END AS "Предыдущее значение"
    FROM change_event AS event
    JOIN object_current AS current_object
      ON current_object.object_id = event.object_id
    LEFT JOIN status_block_current AS current_block
      ON event.entity_type = 'status_block'
     AND current_block.object_id = event.object_id
     AND current_block.block_key = event.entity_key
    WHERE event.previous_value IS NOT NULL
      AND event.previous_value <> 'null'::jsonb
)
SELECT manager_object_detail_link(change_rows.object_id, change_rows.title, latest_week.report_week) AS "Название",
       manager_html_cell("Признак") AS "Признак",
       manager_html_cell("Новое значение") AS "Новое значение",
       manager_html_cell("Предыдущее значение") AS "Предыдущее значение",
       change_rows.title AS "Название для фильтра"
FROM change_rows
CROSS JOIN (SELECT max(report_week) AS report_week FROM v_published_weeks) AS latest_week;

CREATE OR REPLACE VIEW v_manager_status_block_by_week AS
SELECT report_week AS "Неделя отчёта",
       manager_object_detail_link(object_id, title, report_week) AS "Название",
       manager_html_cell(label) AS "Раздел",
       manager_html_cell(value) AS "Описание",
       title AS "Название для фильтра"
FROM v_status_block_by_week
WHERE value IS NOT NULL AND btrim(value) <> '' AND upper(btrim(value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_object_detail_by_week AS
SELECT
    report_week,
    report_week AS "Неделя отчёта",
    object_id,
    manager_object_detail_link(object_id, title, report_week) AS "Название",
    manager_html_cell(topic_status) AS "Статус",
    manager_html_cell(short_status) AS "Краткая сводка",
    manager_html_cell(basis) AS "Основание",
    manager_html_cell(description) AS "Краткое описание",
    as_of_date AS "Данные на дату",
    manager_html_cell(source_attributes ->> 'owner') AS "Ответственный",
    manager_html_cell(source_attributes ->> 'stage') AS "Этап",
    manager_html_cell(source_attributes ->> 'decision') AS "Нужно решить",
    manager_html_cell(source_attributes ->> 'risk') AS "Риск",
    manager_html_cell(source_attributes ->> 'active') AS "В портфеле"
FROM v_object_by_week;

CREATE OR REPLACE VIEW v_manager_status_detail_by_week AS
SELECT
    published.report_week,
    block.object_id,
    manager_object_detail_link(block.object_id, object_snapshot.title, published.report_week) AS "Название",
    manager_html_cell(block.label) AS "Раздел",
    manager_html_cell(block.value) AS "Описание",
    block.position,
    manager_html_cell(block.source_attributes ->> 'block_kind') AS "Тип блока",
    manager_html_cell(block.source_attributes ->> 'url') AS "Ссылка"
FROM published_snapshot AS published
JOIN weekly_status_block_snapshot AS block USING (snapshot_id)
JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = block.snapshot_id AND object_snapshot.object_id = block.object_id
WHERE block.value IS NOT NULL
  AND btrim(block.value) <> ''
  AND upper(btrim(block.value)) NOT IN ('N/A', 'NA');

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
),
all_changes AS (
    SELECT * FROM changes
    UNION ALL
    SELECT * FROM comparison_state
)
SELECT report_week,
       object_id,
       manager_object_detail_link(object_id, title, report_week) AS "Название",
       manager_html_cell(label) AS "Признак",
       manager_html_cell(new_value) AS "Новое значение",
       manager_html_cell(previous_value) AS "Предыдущее значение"
FROM all_changes;

-- Plain text export of published correspondence; PDF queries still use their raw views.
CREATE OR REPLACE VIEW v_mail_by_week AS
SELECT snapshot.report_week, mail.object_id, object_snapshot.title, mail.direction,
       mail.number, mail.mail_date, mail.sender, mail.recipient, mail.content,
       mail.control_deadline, mail.status_comment, mail.source_section, mail.position,
       mail.mail_id, mail.source_attributes
FROM published_snapshot AS published
JOIN weekly_snapshot AS snapshot
  ON snapshot.report_week = published.report_week AND snapshot.snapshot_id = published.snapshot_id
JOIN weekly_mail_snapshot AS mail ON mail.snapshot_id = snapshot.snapshot_id
JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = mail.snapshot_id AND object_snapshot.object_id = mail.object_id;

GRANT SELECT ON v_mail_by_week TO dashboard_reader;

CREATE OR REPLACE VIEW v_manager_mail_detail_by_week AS
SELECT report_week,
       object_id,
       manager_object_detail_link(object_id, title, report_week) AS "Объект",
       CASE direction WHEN 'вх' THEN 'Входящее' ELSE 'Исходящее' END AS "Направление",
       manager_html_cell(number) AS "№", mail_date AS "Дата",
       manager_html_cell(sender) AS "Отправитель",
       manager_html_cell(recipient) AS "Адресат",
       manager_html_cell(content) AS "Содержание",
       control_deadline AS "Контрольный срок",
       manager_html_cell(status_comment) AS "Статус / комментарий",
       manager_html_cell(source_section) AS "Раздел",
       position,
       manager_html_cell(mail_id) AS mail_id,
       manager_html_cell(source_attributes ->> 'reply_required') AS "Нужен ответ",
       manager_html_cell(source_attributes ->> 'reply_to_id') AS "Ответ на письмо",
       manager_html_cell(source_attributes ->> 'url') AS "Ссылка"
FROM v_mail_by_week;

COMMIT;
