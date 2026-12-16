\set ON_ERROR_STOP on

DO $$
DECLARE
    rename_item record;
BEGIN
    FOR rename_item IN
        SELECT * FROM (VALUES
            ('v_manager_object_current', 'Проект', 'Название'),
            ('v_manager_object_current', 'Статус проекта', 'Статус'),
            ('v_manager_object_current', 'Краткий статус', 'Краткая сводка'),
            ('v_manager_attention_current', 'Проект', 'Название'),
            ('v_manager_attention_current', 'Краткий статус', 'Краткая сводка'),
            ('v_manager_attention_current', 'Статус проекта', 'Статус'),
            ('v_manager_status_block_current', 'Проект', 'Название'),
            ('v_manager_published_weeks', 'Проектов', 'Объектов'),
            ('v_manager_object_by_week', 'Проект', 'Название'),
            ('v_manager_object_by_week', 'Статус проекта', 'Статус'),
            ('v_manager_object_by_week', 'Краткий статус', 'Краткая сводка'),
            ('v_manager_status_block_by_week', 'Проект', 'Название'),
            ('v_manager_source_health', 'Таблица', 'Источник'),
            ('v_manager_source_health', 'Данные изменились', 'Последнее изменение'),
            ('v_manager_source_health', 'Проверено', 'Последняя проверка'),
            ('v_manager_source_health', 'Состояние обновления', 'Состояние загрузки'),
            ('v_manager_source_health', 'История', 'Действие')
        ) AS renames(table_name, old_name, new_name)
    LOOP
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = rename_item.table_name
              AND column_name = rename_item.old_name
        ) AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = rename_item.table_name
              AND column_name = rename_item.new_name
        ) THEN
            EXECUTE format(
                'ALTER VIEW public.%I RENAME COLUMN %I TO %I',
                rename_item.table_name,
                rename_item.old_name,
                rename_item.new_name
            );
        END IF;
    END LOOP;
END $$;

CREATE OR REPLACE VIEW v_manager_object_current AS
SELECT
    title AS "Название",
    topic_status AS "Статус",
    short_status AS "Краткая сводка"
FROM v_object_current;

CREATE OR REPLACE VIEW v_manager_attention_current AS
SELECT
    title AS "Название",
    short_status AS "Краткая сводка",
    topic_status AS "Статус"
FROM v_attention_current;

CREATE OR REPLACE VIEW v_manager_status_block_current AS
SELECT
    title AS "Название",
    label AS "Раздел",
    value AS "Описание"
FROM v_status_block_current
WHERE value IS NOT NULL
  AND btrim(value) <> ''
  AND upper(btrim(value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_published_weeks AS
SELECT
    report_week AS "Неделя отчёта",
    as_of_date AS "Данные на дату",
    object_count AS "Объектов"
FROM v_published_weeks;

CREATE OR REPLACE VIEW v_manager_object_by_week AS
SELECT
    report_week AS "Неделя отчёта",
    title AS "Название",
    topic_status AS "Статус",
    short_status AS "Краткая сводка"
FROM v_object_by_week;

CREATE OR REPLACE VIEW v_manager_status_block_by_week AS
SELECT
    report_week AS "Неделя отчёта",
    title AS "Название",
    label AS "Раздел",
    value AS "Описание"
FROM v_status_block_by_week
WHERE value IS NOT NULL
  AND btrim(value) <> ''
  AND upper(btrim(value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_source_health AS
SELECT
    CASE source_key
        WHEN 'status' THEN 'Статусная таблица'
        WHEN 'mail_register' THEN 'Реестр писем'
        ELSE 'Источник данных'
    END AS "Источник",
    last_change_observed_at AS "Последнее изменение",
    last_checked_at AS "Последняя проверка",
    CASE
        WHEN is_stale THEN
            '<span style="color:#B42318;font-weight:600">Нет успешного чтения 30 минут или дольше</span>'
        ELSE
            '<span style="color:#237A57">Последнее успешное чтение было менее 30 минут назад</span>'
    END AS "Состояние загрузки",
    CASE
        WHEN is_stale THEN
            '<a href="/superset/dashboard/portfolio-updates/">История проверок таблиц</a>'
        ELSE ''
    END AS "Действие"
FROM v_source_health;

CREATE OR REPLACE VIEW v_manager_object_changes AS
SELECT
    current_object.title AS "Название",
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
  AND event.previous_value <> 'null'::jsonb;

GRANT SELECT ON
    v_manager_object_current,
    v_manager_attention_current,
    v_manager_status_block_current,
    v_manager_published_weeks,
    v_manager_object_by_week,
    v_manager_status_block_by_week,
    v_manager_source_health,
    v_manager_object_changes
TO dashboard_reader;
