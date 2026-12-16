\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS mail_current (
    mail_id TEXT PRIMARY KEY,
    object_id TEXT NOT NULL REFERENCES object_current(object_id) ON DELETE CASCADE,
    direction TEXT NOT NULL CHECK (direction IN ('вх', 'исх')),
    number TEXT NOT NULL,
    mail_date DATE NOT NULL,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    content TEXT NOT NULL,
    control_deadline DATE,
    status_comment TEXT,
    source_section TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position > 0),
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS mail_current_object_date_idx
    ON mail_current (object_id, mail_date DESC, position);

CREATE TABLE IF NOT EXISTS weekly_mail_snapshot (
    snapshot_id UUID NOT NULL,
    mail_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('вх', 'исх')),
    number TEXT NOT NULL,
    mail_date DATE NOT NULL,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    content TEXT NOT NULL,
    control_deadline DATE,
    status_comment TEXT,
    source_section TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position > 0),
    PRIMARY KEY (snapshot_id, mail_id),
    FOREIGN KEY (snapshot_id, object_id)
        REFERENCES weekly_object_snapshot(snapshot_id, object_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS weekly_mail_snapshot_object_date_idx
    ON weekly_mail_snapshot (snapshot_id, object_id, mail_date DESC, position);

CREATE OR REPLACE VIEW v_manager_mail_detail_by_week AS
SELECT
    snapshot.report_week,
    mail.object_id,
    object_snapshot.title AS "Объект",
    CASE mail.direction WHEN 'вх' THEN 'Входящее' ELSE 'Исходящее' END AS "Направление",
    mail.number AS "№",
    mail.mail_date AS "Дата",
    mail.sender AS "Отправитель",
    mail.recipient AS "Адресат",
    mail.content AS "Содержание",
    mail.control_deadline AS "Контрольный срок",
    mail.status_comment AS "Статус / комментарий",
    mail.source_section AS "Раздел",
    mail.position
FROM published_snapshot AS published
JOIN weekly_snapshot AS snapshot
  ON snapshot.report_week = published.report_week
 AND snapshot.snapshot_id = published.snapshot_id
JOIN weekly_mail_snapshot AS mail
  ON mail.snapshot_id = snapshot.snapshot_id
JOIN weekly_object_snapshot AS object_snapshot
  ON object_snapshot.snapshot_id = mail.snapshot_id
 AND object_snapshot.object_id = mail.object_id;

GRANT SELECT ON v_manager_mail_detail_by_week TO dashboard_reader;

COMMIT;
