\set ON_ERROR_STOP on

DO $$
DECLARE
    rename_item record;
BEGIN
    FOR rename_item IN
        SELECT * FROM (VALUES
            ('v_manager_source_health', 'Источник', 'Таблица'),
            ('v_manager_source_health', 'Последнее изменение данных', 'Данные изменились'),
            ('v_manager_source_health', 'Последняя успешная проверка', 'Проверено'),
            ('v_manager_source_health', 'Состояние', 'Состояние обновления'),
            ('v_manager_source_health', 'Подробнее', 'История'),
            ('v_manager_ingest_log', 'Начало', 'Начало проверки'),
            ('v_manager_ingest_log', 'Завершение', 'Завершение проверки'),
            ('v_manager_ingest_log', 'Действие', 'Что проверялось'),
            ('v_manager_ingest_log', 'Информация', 'Пояснение'),
            ('v_manager_object_current', 'Статус темы', 'Статус проекта'),
            ('v_manager_published_weeks', 'Отчётная неделя', 'Неделя отчёта'),
            ('v_manager_published_weeks', 'Состояние на дату', 'Данные на дату'),
            ('v_manager_object_by_week', 'Отчётная неделя', 'Неделя отчёта'),
            ('v_manager_object_by_week', 'Статус темы', 'Статус проекта'),
            ('v_manager_status_block_by_week', 'Отчётная неделя', 'Неделя отчёта')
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

CREATE OR REPLACE VIEW v_manager_source_health AS
SELECT
    CASE source_key
        WHEN 'status' THEN 'Статусная таблица'
        WHEN 'mail_register' THEN 'Реестр писем'
        ELSE 'Источник данных'
    END AS "Таблица",
    last_change_observed_at AS "Данные изменились",
    last_checked_at AS "Проверено",
    CASE
        WHEN is_stale THEN
            '<span style="color:#B42318;font-weight:600">Нет успешной проверки более 30 минут</span>'
        ELSE
            '<span style="color:#237A57">Обновление в порядке</span>'
    END AS "Состояние обновления",
    CASE
        WHEN is_stale THEN
            '<a href="/superset/dashboard/portfolio-updates/">История проверок таблиц</a>'
        ELSE ''
    END AS "История"
FROM v_source_health;

CREATE OR REPLACE VIEW v_manager_ingest_log AS
SELECT
    started_at AS "Начало проверки",
    completed_at AS "Завершение проверки",
    CASE run_type
        WHEN 'poll' THEN 'Проверка таблиц'
        WHEN 'publish' THEN 'Сохранение отчёта за неделю'
        ELSE 'Обновление данных'
    END AS "Что проверялось",
    CASE status
        WHEN 'succeeded' THEN 'Успешно'
        WHEN 'failed' THEN 'Не обновлено'
        ELSE 'В обработке'
    END AS "Результат",
    CASE
        WHEN status = 'failed' THEN 'Технические подробности доступны администратору.'
        ELSE ''
    END AS "Пояснение"
FROM (
    SELECT started_at, completed_at, run_type, status
    FROM source_ingest_run
    ORDER BY started_at DESC
    LIMIT 20
) AS latest_runs;

CREATE OR REPLACE VIEW v_manager_object_current AS
SELECT
    title AS "Проект",
    topic_status AS "Статус проекта",
    short_status AS "Краткий статус"
FROM v_object_current;

CREATE OR REPLACE VIEW v_manager_attention_current AS
SELECT
    title AS "Проект",
    short_status AS "Краткий статус",
    topic_status AS "Статус проекта"
FROM v_attention_current;

CREATE OR REPLACE VIEW v_manager_published_weeks AS
SELECT
    report_week AS "Неделя отчёта",
    as_of_date AS "Данные на дату",
    object_count AS "Проектов"
FROM v_published_weeks;

CREATE OR REPLACE VIEW v_manager_object_by_week AS
SELECT
    report_week AS "Неделя отчёта",
    title AS "Проект",
    topic_status AS "Статус проекта",
    short_status AS "Краткий статус"
FROM v_object_by_week;

CREATE OR REPLACE VIEW v_manager_status_block_by_week AS
SELECT
    report_week AS "Неделя отчёта",
    title AS "Проект",
    label AS "Раздел",
    value AS "Описание"
FROM v_status_block_by_week
WHERE value IS NOT NULL
  AND btrim(value) <> ''
  AND upper(btrim(value)) NOT IN ('N/A', 'NA');

GRANT SELECT ON
    v_manager_source_health,
    v_manager_ingest_log,
    v_manager_object_current,
    v_manager_attention_current,
    v_manager_published_weeks,
    v_manager_object_by_week,
    v_manager_status_block_by_week
TO dashboard_reader;
