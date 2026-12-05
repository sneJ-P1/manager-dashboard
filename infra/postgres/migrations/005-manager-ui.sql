\set ON_ERROR_STOP on

CREATE OR REPLACE VIEW v_manager_source_health AS
SELECT
    CASE source_key
        WHEN 'status' THEN 'Статусная таблица'
        WHEN 'mail_register' THEN 'Реестр писем'
        ELSE 'Источник данных'
    END AS "Источник",
    last_change_observed_at AS "Последнее изменение данных",
    last_checked_at AS "Последняя успешная проверка",
    CASE
        WHEN is_stale THEN
            '<span style="color:#B42318;font-weight:600">Задержка более 30 минут</span>'
        ELSE
            '<span style="color:#237A57">Данные обновляются вовремя</span>'
    END AS "Состояние",
    CASE
        WHEN is_stale THEN
            '<a href="/superset/dashboard/portfolio-updates/">Посмотреть обновления</a>'
        ELSE ''
    END AS "Подробнее"
FROM v_source_health;

CREATE OR REPLACE VIEW v_manager_ingest_log AS
SELECT
    started_at AS "Начало",
    completed_at AS "Завершение",
    CASE run_type
        WHEN 'poll' THEN 'Проверка данных'
        WHEN 'publish' THEN 'Публикация сводки'
        ELSE 'Обновление данных'
    END AS "Действие",
    CASE status
        WHEN 'succeeded' THEN 'Успешно'
        WHEN 'failed' THEN 'Не обновлено'
        ELSE 'В обработке'
    END AS "Результат",
    CASE
        WHEN status = 'failed' THEN 'Технические подробности доступны администратору.'
        ELSE ''
    END AS "Информация"
FROM (
    SELECT started_at, completed_at, run_type, status
    FROM source_ingest_run
    ORDER BY started_at DESC
    LIMIT 20
) AS latest_runs;

GRANT SELECT ON v_manager_source_health, v_manager_ingest_log TO dashboard_reader;
