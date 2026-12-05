\set ON_ERROR_STOP on

ALTER TABLE source_state
    ADD COLUMN IF NOT EXISTS source_modified_at TIMESTAMPTZ;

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
    END AS problem_link_html,
    source_modified_at
FROM source_state;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'v_manager_source_health'
          AND column_name = 'Действие'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'v_manager_source_health'
          AND column_name = 'История проверки'
    ) THEN
        ALTER VIEW v_manager_source_health RENAME COLUMN "Действие" TO "История проверки";
    END IF;
END $$;

DROP VIEW IF EXISTS v_manager_source_health;
CREATE VIEW v_manager_source_health AS
SELECT
    CASE source_key
        WHEN 'status' THEN 'Статусная таблица'
        WHEN 'mail_register' THEN 'Реестр писем'
        ELSE 'Источник данных'
    END AS "Источник",
    COALESCE(source_modified_at, last_change_observed_at) AT TIME ZONE 'Europe/Moscow' AS "Последнее изменение",
    last_checked_at AT TIME ZONE 'Europe/Moscow' AS "Последняя проверка",
    CASE
        WHEN is_stale THEN
            '<span style="color:#B42318;font-weight:600">Чтение не подтверждено более 30 минут</span>'
        ELSE
            '<span style="color:#237A57">Чтение прошло успешно</span>'
    END AS "Состояние загрузки",
    CASE
        WHEN is_stale THEN
            '<a href="/superset/dashboard/portfolio-updates/">Открыть журнал</a>'
        ELSE ''
    END AS "История проверки"
FROM v_source_health;

CREATE OR REPLACE VIEW v_manager_attention_current AS
WITH attention_rows AS (
    SELECT title, short_status, topic_status
    FROM v_attention_current
)
SELECT
    title AS "Название",
    short_status AS "Краткая сводка",
    topic_status AS "Статус"
FROM attention_rows
UNION ALL
SELECT
    '—'::TEXT,
    'Сейчас нет объектов, требующих внимания.'::TEXT,
    '—'::TEXT
WHERE EXISTS (SELECT 1 FROM v_object_current)
  AND NOT EXISTS (SELECT 1 FROM attention_rows);

CREATE OR REPLACE VIEW v_manager_object_changes AS
WITH change_rows AS (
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
      AND event.previous_value <> 'null'::jsonb
)
SELECT * FROM change_rows
UNION ALL
SELECT
    '—'::TEXT,
    'Пока изменений нет'::TEXT,
    'Новые изменения появятся здесь после обновления таблицы.'::TEXT,
    '—'::TEXT
WHERE EXISTS (SELECT 1 FROM object_current)
  AND NOT EXISTS (SELECT 1 FROM change_rows);

GRANT SELECT ON v_source_health, v_manager_source_health, v_manager_object_changes
    TO dashboard_reader;
