# Резервное копирование и восстановление

Цель: вернуть **одну согласованную поставку, обе БД и историю отправок**, не перезаписывая работающую установку. Согласуйте с владельцем допустимую потерю данных (RPO) и время простоя (RTO). Воскресный таймер сам по себе допускает потерю почти недели изменений, а при пропуске задания и больше. Восстановление книг Google в этот процесс не входит.

## Что должно сохраниться

| Где | Состав и ограничение |
| --- | --- |
| Зашифрованный снимок Restic | `dashboard_data.dump`, `superset_meta.dump` и `manifest.txt`. [Скрипт](../infra/backup/backup.sh) запускает `pg_dump` последовательно, единого момента времени между БД нет. Для контрольного снимка исключите параллельные публикации, изменение панелей и рассылки. |
| Защищённое хранилище конфигурации | Совместимая версия файлов и образов, имя проекта, `.env`, рабочая схема, ключ Google, исходный `SUPERSET_SECRET_KEY` и пароли БД. Роли кластера создаются скриптами инициализации, не отдельными дампами. |
| Независимое хранилище секретов | Пароль Restic. Без него восстановление из этого репозитория невозможно. Не храните его единственную копию рядом с данными. |
| Закрытый архив отчётов | Всё содержимое `REPORT_OUTPUT_PATH`, особенно `log/delivery-reservations/` и `log/report-deliveries.jsonl`. Потеря отметок может привести к повторной отправке. |

## Создание и проверка копии

Из рабочей директории под служебной учётной записью задайте `BACKUP_STORAGE_PATH` на отдельном диске или смонтированном хранилище. Проверьте фактическое монтирование, доступ записи и свободное место. Стабильный `BACKUP_HOSTNAME` определяет группу снимков. Файл `secrets/restic-password` должен быть доступен только владельцу. `BACKUP_TMPFS_SIZE` (по умолчанию `1g`) должен вместить оба несжатых дампа и кэш Restic одновременно.

```sh
chmod 600 secrets/restic-password
podman-compose --profile backup build postgres-backup
```

Только для **нового пустого** репозитория однократно выполните `podman-compose --profile backup run --rm postgres-backup init`. Ошибка пароля или пропавшее монтирование существующего хранилища не повод инициализировать его заново.

```sh
podman-compose --profile backup run --rm postgres-backup run
podman-compose --profile backup run --rm postgres-backup snapshots
podman-compose --profile backup run --rm postgres-backup check
```

`run` после записи запускает очистку `forget --prune` с сохранением 12 недельных, 12 месячных и 5 годовых снимков по имени узла и метке `manager-dashboard`. Не запускайте его на чужом репозитории. При ошибке очистки проверьте, не создан ли уже снимок. Сохраните ID и результат проверки. [restic check](https://restic.readthedocs.io/en/stable/045_working_with_repos.html) без чтения всех данных не подтверждает, что дампы восстановятся.

## Репетиция на отдельном узле

**Только на изолированном узле без рабочей установки, таймеров и исходящего SMTP.** Нужны доверенные дампы: [pg_restore](https://www.postgresql.org/docs/16/app-pgrestore.html) исполняет содержимое архива с полномочиями восстанавливающей роли. Не используйте тот же каталог и bind-монты `:Z` двух проектов на одном хосте: SELinux может перемаркировать файлы.

1. Разверните [совместимую версию](installation.md) в отдельном каталоге. Верните конфигурацию и пароль Restic, проверьте имя узла и путь к **копии** репозитория. Доступ на запись нужен для блокировок Restic. Укажите отдельный пустой `REPORT_OUTPUT_PATH`, `REPORT_DELIVERY_MODE=simulated` и `SUPERSET_BOOTSTRAP_LOCAL_USERS=false`. Не переносите в репетицию SMTP-пароль и ключ Google. Не включайте SMTP после реального восстановления, пока не сверите сохранённый YAML, разрешённые домены, резерв слотов в `report_schedule_slot` и события relay после времени последнего восстановленного снимка.
2. Убедитесь, что доступны совместимые образы. При необходимости соберите их на этом узле до отключения сети: `podman-compose build superset ingester` и `podman-compose --profile backup build postgres-backup`. В каталоге поставки посмотрите список снимков. Команда не запускает PostgreSQL.

```sh
podman-compose --profile backup run --no-deps --rm -T postgres-backup snapshots
```

3. Выберите один снимок до инцидента. В следующем блоке впишите его точный ID вместо `SNAPSHOT_ID`. Выполняйте весь блок в отдельном Bash-сеансе. При любой ошибке остановитесь. Дампы в `dumps` не зашифрованы, используйте закрытый диск с запасом места. Имена проекта и временного каталога запишите для последующей проверки.

```sh
set -eu
umask 077
snapshot='SNAPSHOT_ID'
test "$snapshot" != SNAPSHOT_ID
dumps=$(mktemp -d)
project="md-restore-$(date -u +%Y%m%d%H%M%S)-$$"
printf 'project=%s dumps=%s\n' "$project" "$dumps"
dc() { podman-compose -p "$project" "$@"; }
backup() { dc --profile backup run --no-deps --rm -T postgres-backup "$@"; }
pg() { dc exec -T postgres "$@"; }

backup check
backup ls "$snapshot"
backup dump "$snapshot" /tmp/manager-dashboard-backup/manifest.txt
dc up -d --wait --wait-timeout 300 postgres
for db in dashboard_data superset_meta; do
    backup dump "$snapshot" "/tmp/manager-dashboard-backup/$db.dump" > "$dumps/$db.dump"
    test -s "$dumps/$db.dump"
    pg pg_restore --list < "$dumps/$db.dump" > "$dumps/$db.list"
done

# Прервать операцию, если проект не похож на новую установку.
test "$(pg psql -XAt -U postgres -d dashboard_data -c 'SELECT count(*) FROM source_ingest_run')" = 0
test "$(pg psql -XAt -U postgres -d superset_meta -c "SELECT to_regclass('public.dashboards') IS NULL")" = t

pg psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
ALTER DATABASE dashboard_data RENAME TO dashboard_data_empty;
ALTER DATABASE superset_meta RENAME TO superset_meta_empty;
CREATE DATABASE dashboard_data OWNER dashboard_app;
CREATE DATABASE superset_meta OWNER superset_app;
GRANT CONNECT ON DATABASE dashboard_data TO dashboard_ingest, dashboard_reader, dashboard_report;
SQL

for db in dashboard_data superset_meta; do
    pg pg_restore -U postgres -d "$db" --single-transaction --exit-on-error < "$dumps/$db.dump"
done
pg psql -X -v ON_ERROR_STOP=1 -U postgres -d dashboard_data <<'SQL'
SELECT datname, pg_get_userbyid(datdba) AS owner FROM pg_database
WHERE datname IN ('dashboard_data', 'superset_meta');
SELECT count(*) AS objects FROM object_current;
SELECT report_week, revision, object_count FROM v_published_weeks ORDER BY report_week DESC LIMIT 3;
SELECT * FROM v_report_readiness;
SQL
pg psql -X -v ON_ERROR_STOP=1 -U postgres -d superset_meta <<'SQL'
SELECT count(*) AS dashboards FROM dashboards;
SELECT count(*) AS charts FROM slices;
SQL
```

Два восстановления выполняются в отдельных транзакциях. Если любое не удалось, не переключайте трафик. Сохраните код ошибки, проверьте версии, роли, место и архивы. Начните заново на другом чистом томе. Не пытайтесь очистить рабочую БД.

## Приёмка и возврат в работу

Проверьте владельцев `dashboard_app` и `superset_app`, сверьте объекты, недели, ревизии и состав панелей с контрольными значениями до сбоя. Для старого снимка может потребоваться [обновление схемы](operations.md#обновление-и-восстановление). До проверки используйте версию приложения, соответствующую снимку. Для текущей поставки на чистом стенде ожидаются пять управляемых панелей и 16 диаграмм. Не запускайте provisioner для маскировки отсутствующих метаданных.

Продолжайте в том же сеансе с функцией `dc` и тем же проектом. Не запускайте `ingester` до окончания сверки.

```sh
dc up -d --wait --wait-timeout 300 superset nginx
curl -fsS http://127.0.0.1:8088/health
```

- Подставьте настроенный порт. Войдите под разрешёнными тестовыми учётными записями, проверьте роли, фильтры, карточку и письмо по [сценарию приёмки](maintenance.md#приёмка). Если есть опубликованная неделя, выполните `dc --profile report run --rm weekly-report report --sample`, проверьте PDF. Старая копия закономерно может показывать устаревшие источники.
- Зафиксируйте ID снимка, версию, фактическое время до доступности, дату последних восстановленных данных, ошибки и решение о пригодности. Удалите временные незашифрованные дампы по правилам хранения. Сохраните старый том и проект репетиции до решения владельца.
- При реальном переключении сначала убедитесь, что предыдущий экземпляр и его таймеры остановлены. Верните рабочие пути, секреты и **последнее известное** состояние резервов доставки, сверьте отправки после снимка с почтовой системой. При сомнении оставьте имитацию.
- Привяжите службы к принятому имени проекта и тому. Штатные шаблоны запускают `podman-compose` без `-p`: они не выберут временный проект автоматически. Проверьте монтирование до старта. Верните чтение книг, проверьте первый опрос и согласуйте расхождения с владельцем. Включайте [расписание](operations.md#расписание-и-резервное-копирование) последним.
