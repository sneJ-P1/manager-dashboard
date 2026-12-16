\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE dashboard_app;

ALTER TABLE source_ingest_run ADD COLUMN IF NOT EXISTS source_format text NOT NULL DEFAULT 'legacy';
ALTER TABLE weekly_snapshot ADD COLUMN IF NOT EXISTS source_format text NOT NULL DEFAULT 'legacy';

ALTER TABLE object_current ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';
ALTER TABLE status_block_current ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';
ALTER TABLE mail_current ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';
ALTER TABLE weekly_object_snapshot ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';
ALTER TABLE weekly_status_block_snapshot ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';
ALTER TABLE weekly_mail_snapshot ADD COLUMN IF NOT EXISTS source_attributes jsonb NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS task_current (
    task_id text PRIMARY KEY,
    object_id text NOT NULL REFERENCES object_current(object_id),
    action text NOT NULL,
    owner text NOT NULL,
    due_on date,
    state text NOT NULL CHECK (state IN ('Открыто', 'Выполнено', 'Снято')),
    task_kind text NOT NULL CHECK (task_kind IN ('Обязательство', 'План')),
    mail_id text REFERENCES mail_current(mail_id) DEFERRABLE INITIALLY DEFERRED,
    started_on date,
    closed_on date,
    note text,
    CHECK ((state = 'Открыто') = (closed_on IS NULL))
);
CREATE INDEX IF NOT EXISTS task_current_object_idx ON task_current(object_id, due_on);

CREATE TABLE IF NOT EXISTS weekly_task_snapshot (
    snapshot_id uuid NOT NULL,
    task_id text NOT NULL,
    object_id text NOT NULL,
    action text NOT NULL,
    owner text NOT NULL,
    due_on date,
    state text NOT NULL,
    task_kind text NOT NULL,
    mail_id text,
    started_on date,
    closed_on date,
    note text,
    PRIMARY KEY (snapshot_id, task_id),
    FOREIGN KEY (snapshot_id, object_id) REFERENCES weekly_object_snapshot(snapshot_id, object_id) ON DELETE CASCADE,
    FOREIGN KEY (snapshot_id, mail_id) REFERENCES weekly_mail_snapshot(snapshot_id, mail_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX IF NOT EXISTS weekly_task_object_idx ON weekly_task_snapshot(snapshot_id, object_id, due_on);

-- Both are views of accepted/saved data, not separate sources of truth.
CREATE OR REPLACE VIEW v_mtp_tasks AS
WITH rows AS (
    SELECT NULL::date AS report_week, task.task_id, task.object_id, task.mail_id,
           task.action, task.owner, task.due_on, task.state, task.task_kind,
           task.started_on, task.closed_on, task.note,
           obj.title, obj.as_of_date, obj.source_attributes ->> 'active' AS active
    FROM task_current task JOIN object_current obj USING (object_id)
    UNION ALL
    SELECT pub.report_week, task.task_id, task.object_id, task.mail_id,
           task.action, task.owner, task.due_on, task.state, task.task_kind,
           task.started_on, task.closed_on, task.note,
           obj.title, obj.as_of_date, obj.source_attributes ->> 'active'
    FROM published_snapshot pub
    JOIN weekly_task_snapshot task ON task.snapshot_id = pub.snapshot_id
    JOIN weekly_object_snapshot obj ON obj.snapshot_id = task.snapshot_id AND obj.object_id = task.object_id
)
SELECT report_week, task_id, object_id, mail_id, title AS "Объект", action AS "Поручение",
       owner AS "Ответственный", due_on AS "Контрольный срок", state AS "Состояние", task_kind AS "Тип",
       started_on AS "Начато", closed_on AS "Закрыто", note AS "Примечание", active AS "В портфеле",
       CASE WHEN state <> 'Открыто' THEN NULL
            WHEN task_kind = 'План' THEN 'План'
            WHEN due_on IS NULL THEN 'Без срока'
            WHEN due_on < as_of_date THEN 'Просрочено'
            WHEN due_on = as_of_date THEN 'Срок сегодня'
            ELSE 'В срок'
       END AS "Оценка срока"
FROM rows;

CREATE OR REPLACE VIEW v_manager_task_current AS
SELECT task_id, object_id, mail_id, "Объект", "Поручение", "Ответственный", "Контрольный срок",
       "Состояние", "Тип", "Начато", "Закрыто", "Примечание", "В портфеле", "Оценка срока"
FROM v_mtp_tasks WHERE report_week IS NULL;

CREATE OR REPLACE VIEW v_manager_task_by_week AS
SELECT * FROM v_mtp_tasks WHERE report_week IS NOT NULL;

CREATE OR REPLACE VIEW v_attention_current AS
SELECT object_id, title, topic_status, short_status, as_of_date
FROM object_current
WHERE CASE WHEN source_attributes = '{}'::jsonb
    THEN lower(trim(COALESCE(topic_status, ''))) = 'требует внимания'
    ELSE source_attributes ->> 'active' = 'Да' AND topic_status = 'Нужно решение'
END;

CREATE OR REPLACE VIEW v_manager_object_current AS
WITH latest_week AS (SELECT max(report_week) AS report_week FROM v_published_weeks)
SELECT manager_object_detail_link(obj.object_id, obj.title, latest_week.report_week) AS "Название",
       obj.topic_status AS "Статус", obj.short_status AS "Краткая сводка",
       obj.title AS "Название для фильтра", obj.object_id,
       obj.source_attributes ->> 'owner' AS "Ответственный",
       obj.source_attributes ->> 'stage' AS "Этап",
       obj.source_attributes ->> 'decision' AS "Нужно решить",
       obj.source_attributes ->> 'risk' AS "Риск"
FROM object_current obj CROSS JOIN latest_week
WHERE obj.source_attributes ->> 'active' IS DISTINCT FROM 'Нет';

CREATE OR REPLACE VIEW v_object_by_week AS
SELECT pub.report_week, snapshot.as_of_date AS snapshot_as_of_date, snapshot.revision,
       snapshot.published_at, obj.object_id, obj.title, obj.topic_status, obj.short_status,
       obj.basis, obj.description, obj.as_of_date, obj.source_sheet, obj.source_hash, obj.source_attributes
FROM published_snapshot pub
JOIN weekly_snapshot snapshot USING (report_week, snapshot_id)
JOIN weekly_object_snapshot obj USING (snapshot_id);

CREATE OR REPLACE VIEW v_manager_object_detail_by_week AS
SELECT pub.report_week, pub.report_week AS "Неделя отчёта", obj.object_id, obj.title AS "Название",
       obj.topic_status AS "Статус", obj.short_status AS "Краткая сводка", obj.basis AS "Основание",
       obj.description AS "Краткое описание", obj.as_of_date AS "Данные на дату",
       obj.source_attributes ->> 'owner' AS "Ответственный", obj.source_attributes ->> 'stage' AS "Этап",
       obj.source_attributes ->> 'decision' AS "Нужно решить", obj.source_attributes ->> 'risk' AS "Риск",
       obj.source_attributes ->> 'active' AS "В портфеле"
FROM published_snapshot pub JOIN weekly_object_snapshot obj USING (snapshot_id);

CREATE OR REPLACE VIEW v_manager_status_detail_by_week AS
SELECT pub.report_week, block.object_id, obj.title AS "Название", block.label AS "Раздел",
       block.value AS "Описание", block.position,
       block.source_attributes ->> 'block_kind' AS "Тип блока", block.source_attributes ->> 'url' AS "Ссылка"
FROM published_snapshot pub
JOIN weekly_status_block_snapshot block USING (snapshot_id)
JOIN weekly_object_snapshot obj ON obj.snapshot_id = block.snapshot_id AND obj.object_id = block.object_id
WHERE block.value IS NOT NULL AND btrim(block.value) <> '' AND upper(btrim(block.value)) NOT IN ('N/A', 'NA');

CREATE OR REPLACE VIEW v_manager_mail_detail_by_week AS
SELECT pub.report_week, mail.object_id, obj.title AS "Объект",
       CASE mail.direction WHEN 'вх' THEN 'Входящее' ELSE 'Исходящее' END AS "Направление",
       mail.number AS "№", mail.mail_date AS "Дата", mail.sender AS "Отправитель",
       mail.recipient AS "Адресат", mail.content AS "Содержание", mail.control_deadline AS "Контрольный срок",
       mail.status_comment AS "Статус / комментарий", mail.source_section AS "Раздел", mail.position,
       mail.mail_id, mail.source_attributes ->> 'reply_required' AS "Нужен ответ",
       mail.source_attributes ->> 'reply_to_id' AS "Ответ на письмо",
       mail.source_attributes ->> 'url' AS "Ссылка"
FROM published_snapshot pub
JOIN weekly_mail_snapshot mail USING (snapshot_id)
JOIN weekly_object_snapshot obj ON obj.snapshot_id = mail.snapshot_id AND obj.object_id = mail.object_id;

GRANT SELECT ON v_manager_task_current, v_manager_task_by_week TO dashboard_reader;
COMMIT;
