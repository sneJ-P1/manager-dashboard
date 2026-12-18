\set ON_ERROR_STOP on
-- Run only against the isolated pipeline test database. Leave no fixture behind.
BEGIN;
SET LOCAL ROLE dashboard_app;

INSERT INTO source_ingest_run (run_id, started_at, completed_at, status)
VALUES ('00000000-0000-0000-0000-000000000020', now(), now(), 'succeeded');
INSERT INTO source_state
    (source_key, content_hash, last_success_at, last_change_observed_at, last_run_id)
VALUES ('status', repeat('0',64), now(), now(), '00000000-0000-0000-0000-000000000020');
INSERT INTO object_current
    (object_id, title, topic_status, short_status, basis, description, as_of_date,
     source_key, source_sheet, source_hash, raw_rows, updated_at)
VALUES ('navigation-a', 'Парк O''Reilly! <I> & "Юг"', 'Требует внимания',
        '<Раздел> & ''Статус''', '<Раздел> & ''Статус''', '<Раздел> & ''Статус''', DATE '2026-12-14',
        'status', 'Учебный источник', repeat('0',64), '[]', now());

INSERT INTO weekly_snapshot (snapshot_id, report_week, revision, as_of_date, published_at, content_hash, created_from_run_id)
VALUES
    ('00000000-0000-0000-0000-000000000021', DATE '2026-12-07', 1, DATE '2026-12-07',
     now()-interval '7 days', repeat('0',64), '00000000-0000-0000-0000-000000000020'),
    ('00000000-0000-0000-0000-000000000022', DATE '2026-12-14', 1, DATE '2026-12-14',
     now(), repeat('0',64), '00000000-0000-0000-0000-000000000020');
INSERT INTO published_snapshot SELECT report_week, snapshot_id, published_at FROM weekly_snapshot;
INSERT INTO weekly_object_snapshot
    (snapshot_id, object_id, title, topic_status, short_status, basis, description, as_of_date,
     source_key, source_sheet, source_hash)
SELECT snapshot_id, object_id, title,
       CASE WHEN s.report_week=DATE '2026-12-07' THEN '<Раздел> & ''Статус''' ELSE topic_status END,
       short_status, basis, description, s.as_of_date, source_key, source_sheet, source_hash
FROM weekly_snapshot s CROSS JOIN object_current o;
INSERT INTO status_block_current (object_id, block_key, label, value, position, raw_row, updated_at)
VALUES ('navigation-a', 'phase', '<Раздел> & ''Статус''', '<Раздел> & ''Статус''', 1, '[]', now());
INSERT INTO weekly_status_block_snapshot (snapshot_id, object_id, block_key, label, value, position)
SELECT snapshot_id, object_id, block_key, label, value, position FROM weekly_snapshot CROSS JOIN status_block_current;
INSERT INTO change_event
    (run_id, object_id, entity_type, entity_key, field_key, previous_value, new_value, detected_at)
VALUES ('00000000-0000-0000-0000-000000000020', 'navigation-a', 'status_block', 'phase', 'value',
        jsonb_build_array('label', '<Раздел> & ''Статус'''), jsonb_build_array('label', '<Раздел> & ''Статус'''), now());
INSERT INTO weekly_mail_snapshot
    (snapshot_id, mail_id, object_id, direction, number, mail_date, sender, recipient, content,
     control_deadline, status_comment, source_section, position)
VALUES ('00000000-0000-0000-0000-000000000021', 'mail-navigation', 'navigation-a', 'вх',
        '<№>', DATE '2026-12-07', '<Раздел> & ''Статус''', '<Раздел> & ''Статус''',
        '<Раздел> & ''Статус''', DATE '2026-12-08', '<Раздел> & ''Статус''', '<Раздел> & ''Статус''', 1);
RESET ROLE;

SET LOCAL ROLE dashboard_reader;
SET LOCAL DateStyle TO 'SQL, DMY';
DO $body$
DECLARE
    object_title TEXT := 'Парк O''Reilly! <I> & "Юг"';
    raw_text TEXT := '<Раздел> & ''Статус''';
    encoded TEXT := '<span>&lt;Раздел&gt; &amp; &#39;Статус&#39;</span>';
    old_week DATE := DATE '2026-12-07';
    new_week DATE := DATE '2026-12-14';
    old_link TEXT := manager_object_detail_link('navigation-a', object_title, old_week);
    new_link TEXT := manager_object_detail_link('navigation-a', object_title, new_week);
    no_week_link TEXT := manager_object_detail_link('navigation-a', object_title, NULL);
BEGIN
    IF new_link NOT LIKE '<a href="/superset/dashboard/object-detail/?native_filters=%'
       OR position('O%21%27Reilly%21%21' IN new_link) = 0
       OR position('2026-12-14' IN new_link) = 0 OR position('2026-12-07' IN old_link) = 0
       OR new_link NOT LIKE '%">Парк O&#39;Reilly! &lt;I&gt; &amp; &quot;Юг&quot;</a>'
       OR position('NATIVE_FILTER-report-week' IN no_week_link) <> 0 THEN
        RAISE EXCEPTION 'Invalid escaping or week in card link';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM v_manager_object_current
                   WHERE "Название"=new_link AND "Название для фильтра"=object_title AND "Краткая сводка"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_attention_current
                      WHERE "Название"=new_link AND "Название для фильтра"=object_title AND "Краткая сводка"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_object_changes WHERE "Название"=new_link AND "Название для фильтра"=object_title
                      AND "Признак"=encoded AND "Новое значение"=encoded AND "Предыдущее значение"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_object_by_week WHERE "Неделя отчёта"=old_week
                      AND "Название"=old_link AND "Название для фильтра"=object_title AND "Статус"=encoded
                      AND "Краткая сводка"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_status_block_by_week WHERE "Неделя отчёта"=old_week
                      AND "Название"=old_link AND "Название для фильтра"=object_title
                      AND "Раздел"=encoded AND "Описание"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_object_detail_by_week WHERE report_week=old_week AND "Название"=old_link
                      AND "Статус"=encoded AND "Краткая сводка"=encoded AND "Основание"=encoded AND "Краткое описание"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_status_detail_by_week WHERE report_week=old_week AND "Название"=old_link
                      AND "Раздел"=encoded AND "Описание"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_object_changes_by_week WHERE report_week=new_week AND "Название"=new_link
                      AND "Признак"='Статус' AND "Предыдущее значение"=encoded)
       OR NOT EXISTS (SELECT 1 FROM v_manager_mail_detail_by_week WHERE report_week=old_week AND "Объект"=old_link
                      AND "№"='<span>&lt;№&gt;</span>' AND "Отправитель"=encoded AND "Адресат"=encoded
                      AND "Содержание"=encoded AND "Статус / комментарий"=encoded AND "Раздел"=encoded) THEN
        RAISE EXCEPTION 'A display view lost data, leaked unescaped source text or selected a wrong week';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM v_mail_by_week m WHERE report_week=old_week AND m.title=object_title
                   AND m.content=raw_text AND m.number='<№>')
       OR NOT EXISTS (SELECT 1 FROM v_object_by_week o WHERE report_week=old_week
                      AND o.title=object_title AND o.short_status=raw_text) THEN
        RAISE EXCEPTION 'Raw export or report text was modified by display escaping';
    END IF;
END
$body$;
ROLLBACK;
