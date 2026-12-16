# Руководство эксплуатации

Команды выполняются под служебной учётной записью из `~/manager-dashboard`. Встроенные шаблоны systemd рассчитаны на этот путь. Подготовка рабочей копии для каждого формата описана в [инструкции по установке](installation.md).

## Первый запуск

Подготовьте каталог и шаблон настроек.

```sh
umask 077
cp -n .env.example .env
mkdir -p secrets output
chmod 700 secrets output
chmod 600 .env
```

1. В `.env` задайте уникальные пароли, случайный `SUPERSET_SECRET_KEY` длиной не менее 32 символов и ID обеих таблиц. Сохраните ключ Superset в хранилище секретов вместе с конфигурацией.
2. Положите ключ сервисного аккаунта с правом Viewer в `secrets/google-service-account.json` с правами `0600`. Настройте `SOURCE_LAYOUT_PATH` по [примеру](../ingest/source-layout.json). Сверьте постоянные ID, названия листов, диапазоны и минимальное число строк. Убедитесь, что в Google Cloud включён Sheets API. Для чтения времени изменения книги нужен Drive API.
3. Для изолированного стенда включите `SUPERSET_BOOTSTRAP_LOCAL_USERS=true` и задайте три отдельных пароля. Bootstrap создаёт `local-admin`, `manager-demo` и `operator-demo`. Для корпоративного контура сначала согласуйте интеграцию входа. При отключённом bootstrap provisioner требует уже созданную уполномоченную учётную запись и её параметры `SUPERSET_PROVISION_USERNAME` и `SUPERSET_PROVISION_PASSWORD`.

```sh
chmod 600 secrets/google-service-account.json
podman-compose up -d --build --wait --wait-timeout 300 postgres superset nginx ingester
podman-compose --profile provision run --rm dashboard-provisioner
curl -fsS http://127.0.0.1:8088/health
```

После запуска проверьте историю чтения обеих таблиц в Superset. Если используете другой `SUPERSET_PORT`, подставьте его в URL. Запрос `/health` проверяет доступность Superset через Nginx. Для доступа с других машин согласуйте HTTPS, DNS, доверенный прокси и обработку Host, cookies и заголовков. Встроенный Nginx принимает Host `127.0.0.1` и `localhost`.

| Роль Superset | Проверка при передаче |
| --- | --- |
| Руководитель · Gamma | Открываются обзор и карточки. Технический журнал недоступен. |
| Оператор · Gamma + DashboardOperator | Открываются рабочие панели и технический журнал, видны готовность отчёта и результаты операций. |
| Администратор · Admin | Доступны настройка ролей, provision и выгрузка конфигурации. |

## Рабочий цикл

[Сценарии руководителя и оператора](workflows.md) описывают работу с панелями. Команды ниже выполняются на сервере. Проверьте, что обе таблицы успешно прочитаны, и согласуйте с владельцем данных закрытие недели. Для публикации укажите понедельник отчётной недели и дату состояния. Результат отражается в журнале и становится источником PDF.

```sh
podman-compose exec -T ingester python /app/app.py publish --week YYYY-MM-DD --as-of-date YYYY-MM-DD
podman-compose --profile report run --rm weekly-report report-check
podman-compose --profile report run --rm weekly-report report --sample
```

`--sample` создаёт PDF и MIME-файл по последнему опубликованному срезу в локальном каталоге отчётов. Для плановой рассылки настройте `REPORT_DELIVERY_MODE=smtp`, один адрес отправителя, один адрес получателя и relay с STARTTLS или TLS. Перед включением расписания проверьте доставку на согласованный тестовый адрес. При ручной отправке сначала выполните `report-check`. Статус `accepted_by_relay` означает, что relay принял письмо. При `delivery_unknown` сверьте идентификатор сообщения с журналом relay перед повтором. Сохраняйте каталог отчётов вместе с `log/delivery-reservations/` при смене установки. Эти отметки защищают от повторной отправки одной ревизии тому же получателю.

Чтобы вернуть опубликованный срез к существующей ревизии той же недели, подставьте дату понедельника и номер ревизии:

```sh
podman-compose exec -T ingester python /app/app.py rollback \
  --week YYYY-MM-DD --revision 1 --reason 'Возврат к согласованному срезу'
```

Откат меняет выбранную ревизию, сохраняет остальные и записывает причину в журнал. Отправленные письма при этом остаются у получателей.

## Диагностика

| Признак | Действие |
| --- | --- |
| Панель недоступна | Выполните `podman-compose ps`, проверьте `/health`, затем `podman-compose logs --since 30m nginx superset postgres`. Ответ 421 указывает на отклонённый Host. |
| Данные устарели | Откройте технический журнал и выполните `podman-compose logs --since 30m ingester`. Сверьте ID таблиц, Viewer-доступ, сетевую доступность Google APIs, структуру листов и код ошибки. До следующей успешной загрузки остаётся последний успешный набор. |
| Отчёт не готов или не отправился | Проверьте дату и ревизию опубликованного среза, готовность источников, код ошибки в журнале и файл `output/log/report-deliveries.jsonl` или его аналог в настроенном каталоге. |
| Плановое задание пропущено | Проверьте `systemctl --user list-timers 'manager-dashboard-*'` и `journalctl --user -u manager-dashboard-report.service -u manager-dashboard-report-check.service -u manager-dashboard-backup.service --since today`. |

Ошибки Nginx пишутся в журнал контейнера. Журнал HTTP-запросов доступен через `podman-compose exec nginx tail -n 100 /tmp/access.log` и очищается при пересоздании. Порядок хранения и сбора журналов согласуйте с эксплуатацией.

## Расписание и резервное копирование

Перед включением таймеров соберите профиль backup, настройте отдельное хранилище `BACKUP_STORAGE_PATH` и файл `secrets/restic-password` с правами `0600`. Инициализируйте только новый репозиторий Restic.

```sh
podman-compose --profile backup build postgres-backup
podman-compose --profile backup run --rm postgres-backup init
podman-compose --profile backup run --rm postgres-backup run
podman-compose --profile backup run --rm postgres-backup check
```

Установите необходимые шаблоны из `infra/systemd/`, `infra/backup/systemd/` и `infra/report/systemd/` в `~/.config/systemd/user/`. После `systemctl --user daemon-reload` включите согласованные службы и таймеры. Сверьте, что менеджер пользовательских служб работает после выхода и перезагрузки. По шаблонам проверка готовности стартует в понедельник в 09:00, отчёт в 09:45, резервирование в воскресенье в 02:00 с задержкой до 15 минут. Время московское. Снимок Restic включает обе базы. Отдельно храните конфигурацию, секреты, исходное значение ключа Superset и данные о доставках.

## Обновление и восстановление

1. Согласуйте окно, остановите таймеры отчёта и копирования, завершите текущие задания. Зафиксируйте версию и имя Compose-проекта. Сделайте и проверьте резервную копию обеих баз, сохраните конфигурацию и файлы прошлой версии.
2. Для RPM/DEB после обновления пакета перенесите из `/usr/share/manager-dashboard` штатные файлы в рабочий каталог, для архива возьмите их из новой распаковки. Заменяйте только файлы приложения и шаблоны. Сохраните `.env`, секреты, рабочую схему источников, согласованные изменения конфигурации и каталог отчётов. Сохраните имя Compose-проекта и том PostgreSQL.
3. Соберите образы командой `podman-compose build superset ingester`. Остановите загрузчик и Superset. Для базы на 012 задайте `DASHBOARD_REPORT_PASSWORD` в `.env`, пересоздайте PostgreSQL с тем же томом, дождитесь готовности и примените 013, 014 и 015 по порядку. Для базы на 013 примените 014, затем 015. Миграция 015 восстанавливает права резервного копирования журнала отчётов. Если база уже на 014 и резервное копирование упало на `report_operation_run`, остановите задания, примените только 015 и повторите копирование до остальных изменений. Используйте `psql` с остановкой при ошибке:

   ```sh
   podman-compose exec -T postgres pg_isready -h 127.0.0.1 -U postgres -d dashboard_data
   podman-compose exec -T postgres psql -v ON_ERROR_STOP=1 -U postgres -d dashboard_data -f /migrations/014-report-operations.sql
   podman-compose exec -T postgres psql -v ON_ERROR_STOP=1 -U postgres -d dashboard_data -f /migrations/015-report-backup-ownership.sql
   ```

   Для шага 013 используется тот же вызов с `/migrations/013-reliable-publication.sql`. Скрипты первоначальной инициализации срабатывают только на пустом томе. `down -v` удаляет том вместе с обеими базами.
4. Пересоздайте сервисы через `podman-compose up -d --force-recreate superset nginx ingester`, запустите provisioner и проверьте вход, данные, права, `/health` и готовность отчёта. Возобновите расписание после проверок.

При сбое после изменения схемы остановите обновление и сохраните логи. Выберите согласованный снимок Restic и проверьте его целостность и состав:

```sh
podman-compose --profile backup run --no-deps --rm -T postgres-backup snapshots
podman-compose --profile backup run --no-deps --rm -T postgres-backup ls SNAPSHOT_ID
podman-compose --profile backup run --no-deps --rm -T postgres-backup check
```

Сначала восстановите **обе** базы в отдельный Compose-проект с новым томом, отдельной рабочей копией файлов и совместимыми версиями контейнеров. Используйте исходный `.env`, включая прежний `SUPERSET_SECRET_KEY`. Отдельный каталог важен на Podman с SELinux: bind-mount `:Z` получает частную метку контейнера, и две копии проекта не должны одновременно перемаркировать один файл. Пример ниже использует код из совместимого пакета, настроенный `BACKUP_STORAGE_PATH` и исходный `secrets/restic-password`. Для установки из архива скопируйте файлы из распакованного архива вместо `/usr/share/manager-dashboard`. На новом узле заранее соберите образ backup командой `podman-compose --profile backup build postgres-backup` из рабочей копии.

```sh
umask 077
SOURCE_DIR="$HOME/manager-dashboard"
RESTORE_DIR="$HOME/manager-dashboard-restore"
mkdir -m 700 "$RESTORE_DIR"
mkdir -m 700 "$RESTORE_DIR/secrets"
cp -R /usr/share/manager-dashboard/. "$RESTORE_DIR/"
cp "$SOURCE_DIR/.env" "$RESTORE_DIR/.env"
install -m 600 "$SOURCE_DIR/secrets/restic-password" "$RESTORE_DIR/secrets/restic-password"
cd "$RESTORE_DIR" || exit 1

RESTORE_DUMPS=$(mktemp -d) || exit 1
RESTORE_PROJECT=manager-dashboard-restore

# Отдельный проект создаст новый том PostgreSQL и штатные роли.
podman-compose -p "$RESTORE_PROJECT" up -d --wait --wait-timeout 300 postgres

# Сохраните два дампа из одного и того же снимка.
podman-compose --profile backup run --no-deps --rm -T postgres-backup \
  dump SNAPSHOT_ID /tmp/manager-dashboard-backup/dashboard_data.dump \
  > "$RESTORE_DUMPS/dashboard_data.dump"
podman-compose --profile backup run --no-deps --rm -T postgres-backup \
  dump SNAPSHOT_ID /tmp/manager-dashboard-backup/superset_meta.dump \
  > "$RESTORE_DUMPS/superset_meta.dump"

# Очистите только базы нового проекта, сохранив созданные роли.
podman-compose -p "$RESTORE_PROJECT" exec -T postgres \
  psql -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname IN ('dashboard_data', 'superset_meta') AND pid <> pg_backend_pid();
DROP DATABASE dashboard_data;
DROP DATABASE superset_meta;
CREATE DATABASE dashboard_data OWNER dashboard_app;
CREATE DATABASE superset_meta OWNER superset_app;
SQL

podman-compose -p "$RESTORE_PROJECT" exec -T postgres \
  pg_restore -U postgres -d dashboard_data --exit-on-error < "$RESTORE_DUMPS/dashboard_data.dump"
podman-compose -p "$RESTORE_PROJECT" exec -T postgres \
  pg_restore -U postgres -d superset_meta --exit-on-error < "$RESTORE_DUMPS/superset_meta.dump"

# Superset использует восстановленную базу метаданных и исходный ключ.
podman-compose -p "$RESTORE_PROJECT" up -d --wait --wait-timeout 300 superset
podman-compose -p "$RESTORE_PROJECT" exec -T superset python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8088/health', timeout=5).read().decode())"
```

Убедитесь, что владельцы баз и объектов — `dashboard_app` и `superset_app`, восстановлены ожидаемые учётные записи и роли Superset, руководитель не видит журнал, а оператор видит. Сверьте readiness и опубликованный недельный срез. Если проверки прошли, переключайте приложение на восстановленный проект. Удалите временные дампы после проверки, но сохраняйте восстановленный том до завершения приёмки. Сервис backup монтирует Restic-хранилище для записи: Restic создаёт служебную блокировку даже при чтении дампа. Измеренное время на локальном стенде не заменяет замер в контуре заказчика.

## Проверки перед передачей

Назначьте ответственных за сервис, закрытие недели и поддержку. Подтвердите корпоративный вход и HTTPS, контракт таблиц, пробную доставку SMTP, резервирование и пробное восстановление.

Для модульной проверки загрузчика и подготовки отчётов используйте Python 3.12 с зависимостями из `ingest/requirements.txt`:

```sh
python -m unittest discover -s ingest
```
