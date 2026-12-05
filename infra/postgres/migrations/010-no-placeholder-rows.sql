BEGIN;

CREATE OR REPLACE VIEW v_manager_attention_current AS
SELECT
    title AS "Название",
    short_status AS "Краткая сводка",
    topic_status AS "Статус"
FROM v_attention_current;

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
SELECT * FROM change_rows;

COMMIT;
