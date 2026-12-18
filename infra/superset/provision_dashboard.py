from __future__ import annotations

import json
import os
import time
from typing import Any

import requests


BASE_URL = os.environ.get("SUPERSET_BASE_URL", "http://127.0.0.1:8088").rstrip("/")
USERNAME = os.environ.get("SUPERSET_LOCAL_ADMIN_USERNAME", "local-admin")


class SupersetAPI:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.headers: dict[str, str] = {}

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.session.request(
            method,
            f"{BASE_URL}{path}",
            headers=self.headers,
            timeout=30,
            **kwargs,
        )
        if not response.ok:
            if response.status_code >= 500:
                response.raise_for_status()
            raise RuntimeError(f"superset_api_{method.lower()}_{response.status_code}")
        if not response.content:
            return {}
        return response.json()

    def login(self) -> None:
        for attempt in range(30):
            try:
                result = self.request(
                    "POST",
                    "/api/v1/security/login",
                    json={
                        "username": USERNAME,
                        "password": os.environ["SUPERSET_LOCAL_ADMIN_PASSWORD"],
                        "provider": "db",
                        "refresh": True,
                    },
                )
                access_token = result.get("access_token")
                if not access_token:
                    raise RuntimeError("superset_login_missing_token")
                self.headers = {"Authorization": f"Bearer {access_token}"}
                csrf = self.request("GET", "/api/v1/security/csrf_token/").get("result")
                if not csrf:
                    raise RuntimeError("superset_csrf_missing_token")
                self.headers["X-CSRFToken"] = csrf
                self.headers["Content-Type"] = "application/json"
                return
            except requests.RequestException:
                if attempt == 29:
                    raise
                time.sleep(2)


def list_api_items(api: SupersetAPI, path: str) -> list[dict[str, Any]]:
    items = []
    page = 0
    while True:
        response = api.request(
            "GET", path, params={"q": f"(page:{page},page_size:100)"}
        )
        batch = response.get("result", [])
        items.extend(batch)
        count = response.get("count")
        if not batch or (count is not None and len(items) >= count):
            return items
        page += 1


OPERATOR_TABLES = (
    "v_report_readiness", "v_source_health", "v_ingest_log", "v_report_operation_log",
)


def grant_operator_log_dataset_access(
    api: SupersetAPI, role_id: int, database_name: str, dataset_ids: dict[str, int],
) -> None:
    resources = list_api_items(api, "/api/v1/security/permissions-resources/")
    available = {
        item["view_menu"]["name"]: int(item["id"])
        for item in resources
        if item.get("permission", {}).get("name") == "datasource_access"
    }
    required = set()
    for table in OPERATOR_TABLES:
        resource = f"[{database_name}].[{table}](id:{dataset_ids[table]})"
        if resource not in available:
            raise RuntimeError(f"operator_dataset_permission_missing_{table}")
        required.add(available[resource])

    # In the pinned Superset image FAB replaces the entire set on POST.
    path = f"/api/v1/security/roles/{role_id}/permissions"
    current = {int(item["id"]) for item in api.request("GET", f"{path}/")["result"]}
    if not required.issubset(current):
        api.request("POST", path, json={"permission_view_menu_ids": sorted(current | required)})


def table_chart_params(
    dataset_id: int,
    columns: list[str],
    *,
    allow_render_html: bool = False,
    include_search: bool = False,
    server_pagination: bool = False,
    page_length: int = 10,
    conditional_formatting: list[dict[str, Any]] | None = None,
) -> str:
    return json.dumps(
        {
            "datasource": f"{dataset_id}__table",
            "viz_type": "table",
            "query_mode": "raw",
            "all_columns": columns,
            "groupby": [],
            "metrics": [],
            "percent_metrics": [],
            "adhoc_filters": [],
            "row_limit": 10000,
            "order_by_cols": [],
            "order_desc": False,
            "show_totals": False,
            "page_length": page_length,
            "include_search": include_search,
            "server_pagination": server_pagination,
            "server_page_length": page_length,
            "table_timestamp_format": "smart_date",
            "column_config": {},
            "conditional_formatting": conditional_formatting or [],
            "allow_render_html": allow_render_html,
            "extra_form_data": {},
            "url_params": {},
        },
        ensure_ascii=False,
    )


def dashboard_layout(
    chart_ids: list[int],
    *,
    columns_per_row: int = 2,
    row_heights: list[int] | None = None,
) -> str:
    rows = [
        chart_ids[index : index + columns_per_row]
        for index in range(0, len(chart_ids), columns_per_row)
    ]
    row_ids = [f"ROW-{index}" for index in range(1, len(rows) + 1)]
    layout: dict[str, Any] = {
        "ROOT_ID": {"id": "ROOT_ID", "type": "ROOT", "children": ["GRID_ID"], "parents": []},
        "GRID_ID": {
            "id": "GRID_ID",
            "type": "GRID",
            "children": row_ids,
            "parents": ["ROOT_ID"],
        },
    }
    for row_index, row_chart_ids in enumerate(rows, start=1):
        row_id = f"ROW-{row_index}"
        component_ids = [f"CHART-{chart_id}" for chart_id in row_chart_ids]
        layout[row_id] = {
            "id": row_id,
            "type": "ROW",
            "children": component_ids,
            "parents": ["ROOT_ID", "GRID_ID"],
            "meta": {"background": "BACKGROUND_TRANSPARENT"},
        }
        width = 12 // max(1, len(component_ids))
        height = row_heights[min(row_index - 1, len(row_heights) - 1)] if row_heights else 50
        for chart_id, component_id in zip(row_chart_ids, component_ids):
            layout[component_id] = {
                "id": component_id,
                "type": "CHART",
                "children": [],
                "parents": ["ROOT_ID", "GRID_ID", row_id],
                "meta": {"chartId": chart_id, "width": width, "height": height},
            }
    return json.dumps(layout, ensure_ascii=False)


def dashboard_layout_with_markdown(
    chart_ids: list[int],
    markdown: str,
    *,
    row_heights: list[int],
    markdown_height: int = 18,
) -> str:
    layout = json.loads(
        dashboard_layout(chart_ids, columns_per_row=1, row_heights=row_heights)
    )
    row_id = f"ROW-{len(layout['GRID_ID']['children']) + 1}"
    component_id = "MARKDOWN-1"
    layout["GRID_ID"]["children"].append(row_id)
    layout[row_id] = {
        "id": row_id,
        "type": "ROW",
        "children": [component_id],
        "parents": ["ROOT_ID", "GRID_ID"],
        "meta": {"background": "BACKGROUND_TRANSPARENT"},
    }
    layout[component_id] = {
        "id": component_id,
        "type": "MARKDOWN",
        "children": [],
        "parents": ["ROOT_ID", "GRID_ID", row_id],
        "meta": {"width": 12, "height": markdown_height, "code": markdown},
    }
    return json.dumps(layout, ensure_ascii=False)


# Required view contract; some fields are used only by native filters.
DATASET_COLUMNS = {
    "v_object_current": [
        "title", "topic_status", "short_status", "as_of_date", "source_last_checked_at",
        "source_is_stale",
    ],
    "v_status_block_current": [
        "title", "label", "value", "position",
    ],
    "v_source_health": [
        "source_key", "last_checked_at", "last_change_observed_at", "is_stale", "problem_link_html",
        "source_modified_at",
    ],
    "v_ingest_log": [
        "run_id", "started_at", "completed_at", "status", "range_count", "object_count",
        "error_code", "run_type", "requested_week", "publication_revision", "rollback_reason",
        "started_on",
    ],
    "v_report_readiness": [
        "Отчётная неделя", "Свежих источников", "Устаревших источников",
        "Изменились после публикации", "Срез опубликован", "Данные на дату", "Ревизия", "Объектов",
        "Состояние",
    ],
    "v_report_operation_log": [
        "run_id", "operation", "status", "started_at", "completed_at", "report_week", "revision",
        "error_code", "smtp_attempted", "smtp_accepted", "message_id", "started_on",
        "schedule_id", "scheduled_for", "recipient_index",
    ],
    "v_published_weeks": [
        "report_week", "as_of_date", "revision", "published_at", "object_count",
    ],
    "v_object_by_week": [
        "report_week", "snapshot_as_of_date", "revision", "title", "topic_status", "short_status",
        "as_of_date",
    ],
    "v_status_block_by_week": [
        "report_week", "snapshot_as_of_date", "revision", "title", "label", "value", "position",
    ],
    "v_attention_current": [
        "object_id", "title", "topic_status", "short_status", "as_of_date",
    ],
    "v_manager_source_health": [
        "Источник", "Последнее изменение", "Последняя проверка", "Состояние загрузки",
        "История проверки",
    ],
    "v_manager_ingest_log": [
        "Начало проверки", "Завершение проверки", "Что проверялось", "Результат", "Пояснение",
    ],
    "v_manager_object_current": [
        "Название", "Статус", "Краткая сводка", "Название для фильтра", "object_id",
    ],
    "v_manager_attention_current": [
        "Название", "Статус", "Краткая сводка", "Название для фильтра",
    ],
    "v_manager_status_block_current": [
        "Название", "Раздел", "Описание",
    ],
    "v_manager_published_weeks": [
        "Неделя отчёта", "Данные на дату", "Объектов",
    ],
    "v_manager_object_by_week": [
        "Неделя отчёта", "Название", "Статус", "Краткая сводка", "Название для фильтра",
        "object_id",
    ],
    "v_manager_status_block_by_week": [
        "Неделя отчёта", "Название", "Раздел", "Описание", "Название для фильтра",
    ],
    "v_manager_object_changes": [
        "Название", "Признак", "Новое значение", "Предыдущее значение", "Название для фильтра",
    ],
    "v_manager_object_detail_by_week": [
        "report_week", "Неделя отчёта", "object_id", "Название", "Статус", "Краткая сводка",
        "Основание", "Краткое описание", "Данные на дату",
    ],
    "v_manager_status_detail_by_week": [
        "report_week", "object_id", "Название", "Раздел", "Описание", "position",
    ],
    "v_manager_object_changes_by_week": [
        "report_week", "object_id", "Название", "Признак", "Новое значение", "Предыдущее значение",
    ],
    "v_manager_mail_detail_by_week": [
        "report_week", "object_id", "Объект", "Направление", "№", "Дата", "Отправитель", "Адресат",
        "Содержание", "Контрольный срок", "Статус / комментарий", "Раздел", "position",
    ],
}

TASK_TABLE = "v_manager_task_by_week"
TASK_COLUMNS = [
    "report_week", "object_id", "task_id", "mail_id", "Объект", "Поручение",
    "Ответственный", "Контрольный срок", "Состояние", "Тип", "Начато", "Закрыто",
    "Примечание", "В портфеле", "Оценка срока",
]


def dataset_columns(*, mtp_v2: bool) -> dict[str, list[str]]:
    return {**DATASET_COLUMNS, TASK_TABLE: TASK_COLUMNS} if mtp_v2 else DATASET_COLUMNS


def provision_datasets(api: SupersetAPI, database_id: int, *, mtp_v2: bool = False) -> dict[str, int]:
    datasets = list_api_items(api, "/api/v1/dataset/")
    dataset_ids: dict[str, int] = {}
    for table_name, required_columns in dataset_columns(mtp_v2=mtp_v2).items():
        matches = [
            item for item in datasets
            if (item.get("database") or {}).get("id") == database_id
            and item.get("schema") == "public"
            and item.get("table_name") == table_name
            and not item.get("sql")
        ]
        if len(matches) > 1:
            raise RuntimeError(f"dataset_ambiguous_{table_name}")
        if not matches:
            created = api.request(
                "POST",
                "/api/v1/dataset/",
                json={
                    "database": database_id,
                    "schema": "public",
                    "table_name": table_name,
                    "normalize_columns": True,
                },
            )
            dataset_id = int(created["id"])
        else:
            dataset_id = int(matches[0]["id"])
        api.request("PUT", f"/api/v1/dataset/{dataset_id}/refresh", json={})
        detail = api.request("GET", f"/api/v1/dataset/{dataset_id}").get("result", {})
        actual_columns = {column.get("column_name") for column in detail.get("columns", [])}
        if not set(required_columns).issubset(actual_columns):
            raise RuntimeError(f"dataset_columns_mismatch_{table_name}")
        dataset_ids[table_name] = dataset_id
    return dataset_ids


# Each chart belongs to one managed dashboard. None means the named view's
# entire declared projection, never all fields returned by the database.
ChartSpec = tuple[str, str, list[str] | None, str, dict[str, Any]]


LEGACY_CHART_NAMES = {
    "Объекты, требующие внимания": ["Проекты, которым нужно внимание", "Требуют внимания"],
    "Статусы объектов": ["Статусы проектов", "Объекты портфеля"],
    "Свежесть данных": ["Статус обновления таблиц", "Обновление таблиц", "Обновление данных"],
    "История проверок таблиц": ["История обновления данных"],
    "Отчёты за прошлые недели": ["Доступные недели"],
    "Объекты за выбранную неделю": ["Проекты за выбранную неделю", "Объекты по неделе"],
    "Подробности по объектам за неделю": ["Подробности по проектам за неделю", "Блоки статусов по неделе"],
}


# Static, light backgrounds stay legible in either Superset theme; the native
# Table plugin chooses the black/white text with the better contrast ratio.
STATUS_BACKGROUNDS = {
    "critical": "#F9DDE3",
    "warning": "#FFF0CB",
    "positive": "#E0F3E8",
    "progress": "#E1EDFA",
    "neutral": "#EDF0F4",
}
OBJECT_STATUS_TONES = {
    "Требует внимания": "critical",
    "Нужно решение": "critical",
    "Не требует внимания": "positive",
    "Завершено": "positive",
    "В работе": "progress",
    "На паузе": "warning",
}

STATUS_COLUMNS = {
    **dict.fromkeys((
        "v_manager_attention_current", "v_manager_object_current",
        "v_manager_object_by_week", "v_manager_object_detail_by_week",
    ), ("Статус", {
        spelling: tone for label, tone in OBJECT_STATUS_TONES.items()
        for spelling in (label, label.lower(), label.upper())
    })),
    "v_manager_ingest_log": ("Результат", {
        "Успешно": "positive", "Не обновлено": "critical", "В обработке": "progress",
    }),
    "v_ingest_log": ("status", {
        "succeeded": "positive", "failed": "critical", "running": "progress",
    }),
    "v_report_operation_log": ("status", {
        "ready": "positive",
        "accepted_by_relay": "positive",
        "failed": "critical",
        "delivery_unknown": "warning",
        "simulated": "neutral",
    }),
    "v_report_readiness": ("Состояние", {
        "Готов к отправке": "positive",
        "Опрос отклонён: исправьте источник и повторите загрузку": "critical",
        "Опубликован пустой срез": "critical",
        "Нет полной проверки источников": "warning",
        "Есть устаревшие источники": "warning",
        "Срез за неделю не опубликован": "warning",
        "После публикации изменились данные": "warning",
    }),
}


def status_formatting_for(table: str) -> list[dict[str, Any]]:
    def rule(column: str, operator: str, target: str, tone: str) -> dict[str, Any]:
        # Superset 6.1 requires targetValue (even for boolean operators), and "="
        # rather than "==" for exact string equality. Scope is the status cell.
        return {
            "column": column,
            "operator": operator,
            "targetValue": target,
            "colorScheme": STATUS_BACKGROUNDS[tone],
            "objectFormatting": "BACKGROUND_COLOR",
            "useGradient": False,
        }

    if table == "v_source_health":
        return [rule("is_stale", "is true", "", "warning"), rule("is_stale", "is false", "", "positive")]
    if table == "v_manager_source_health":
        # These two labels are generated constants inside <span> in the view,
        # not sheet text. Match the labels, independent of their HTML styles.
        return [
            rule("Состояние загрузки", "containing", "Чтение не подтверждено более 30 минут", "warning"),
            rule("Состояние загрузки", "containing", "Чтение прошло успешно", "positive"),
        ]
    if table in STATUS_COLUMNS:
        column, values = STATUS_COLUMNS[table]
        return [rule(column, "=", label, tone) for label, tone in values.items()]
    return []


def chart_specs(*, mtp_v2: bool) -> dict[str, list[ChartSpec]]:
    specs: dict[str, list[ChartSpec]] = {
        "portfolio-overview": [
            (
                "Объекты, требующие внимания",
                "v_manager_attention_current",
                ["Название", "Статус", "Краткая сводка"],
                "Объекты, по которым нужна реакция. Если их нет, список пуст.",
                {"page_length": 3, "allow_render_html": True},
            ),
            (
                "Статусы объектов",
                "v_manager_object_current",
                ["Название", "Статус", "Краткая сводка"],
                "Текущий статус каждого объекта.",
                {"page_length": 5, "allow_render_html": True},
            ),
            (
                "Изменения на объектах",
                "v_manager_object_changes",
                ["Название", "Признак", "Новое значение", "Предыдущее значение"],
                "Изменения с известным предыдущим значением за все загрузки. Первичная загрузка не учитывается.",
                {"page_length": 5, "allow_render_html": True},
            ),
            (
                "Свежесть данных",
                "v_manager_source_health",
                None,
                "Показывает время последнего изменения таблицы в Google Drive и время последнего успешного чтения.",
                {"allow_render_html": True, "include_search": False, "page_length": 5},
            ),
        ],
        "portfolio-history": [
            (
                "Отчёты за прошлые недели",
                "v_manager_published_weeks",
                ["Неделя отчёта", "Данные на дату", "Объектов"],
                "Опубликованные отчёты и дата, на которую указаны данные.",
                {},
            ),
            (
                "Объекты за выбранную неделю",
                "v_manager_object_by_week",
                ["Название", "Статус", "Краткая сводка"],
                "Состояние объектов в выбранном отчёте.",
                {"allow_render_html": True},
            ),
            (
                "Подробности по объектам за неделю",
                "v_manager_status_block_by_week",
                ["Название", "Раздел", "Описание"],
                "Сохранённые сведения по объектам за выбранную неделю.",
                {"allow_render_html": True},
            ),
        ],
        "object-detail": [
            (
                "Сводка по объекту",
                "v_manager_object_detail_by_week",
                ["Неделя отчёта", "Название", "Статус", "Краткая сводка", "Основание", "Краткое описание", "Данные на дату"],
                "Основные сведения по объекту за выбранную неделю.",
                {"page_length": 1, "allow_render_html": True},
            ),
            (
                "Рабочие блоки объекта",
                "v_manager_status_detail_by_week",
                ["Название", "Раздел", "Описание"],
                "Рабочие разделы и сведения из статусной таблицы.",
                {"page_length": 20, "allow_render_html": True},
            ),
            (
                "Что изменилось на объекте",
                "v_manager_object_changes_by_week",
                ["Название", "Признак", "Новое значение", "Предыдущее значение"],
                "Сравнение с непосредственно предыдущей опубликованной календарной неделей.",
                {"page_length": 10, "allow_render_html": True},
            ),
            (
                "Письма и документы",
                "v_manager_mail_detail_by_week",
                [
                    "Объект", "Направление", "№", "Дата", "Отправитель", "Адресат", "Содержание",
                    "Контрольный срок", "Статус / комментарий", "Раздел",
                ],
                "Входящие и исходящие письма, связанные с выбранным объектом и неделей.",
                {"page_length": 10, "allow_render_html": True},
            ),
        ],
        "portfolio-updates": [
            (
                "История проверок таблиц",
                "v_manager_ingest_log",
                None,
                "Краткий журнал результата обновлений без технических кодов ошибок.",
                {},
            ),
        ],
        "portfolio-logs": [
            (
                "Готовность отчёта",
                "v_report_readiness",
                None,
                "Свежесть источников и публикация среза за текущую неделю.",
                {},
            ),
            (
                "Свежесть источников",
                "v_source_health",
                None,
                "Техническое состояние подключённых источников и переход к полному журналу.",
                {"allow_render_html": True},
            ),
            (
                "Журнал проблем загрузки",
                "v_ingest_log",
                [
                    "run_id", "started_at", "completed_at", "status", "run_type",
                    "requested_week", "publication_revision", "rollback_reason",
                    "range_count", "object_count", "error_code",
                ],
                "Оперативные попытки опроса и публикации недельных срезов.",
                {"include_search": True, "server_pagination": True, "page_length": 20},
            ),
            (
                "История отчётной почты",
                "v_report_operation_log",
                [
                    "run_id", "operation", "status", "started_at", "completed_at", "report_week",
                    "revision", "error_code", "smtp_attempted", "smtp_accepted", "message_id",
                    "schedule_id", "scheduled_for", "recipient_index",
                ],
                "Результаты предварительных проверок и попыток отправки PDF-отчётов.",
                {"include_search": True, "server_pagination": True, "page_length": 20},
            ),
        ],
    }
    if mtp_v2:
        specs["object-detail"].append((
            "Поручения по объекту",
            TASK_TABLE,
            [
                "Поручение", "Ответственный", "Контрольный срок", "Состояние", "Оценка срока",
                "Тип", "Начато", "Закрыто", "Примечание",
            ],
            "Поручения из листа «Контроль» на дату данных выбранной опубликованной недели.",
            {"page_length": 10},
        ))
    return specs


def provision_charts(
    api: SupersetAPI, charts: list[dict[str, Any]], dataset_ids: dict[str, int],
) -> dict[str, dict[str, int]]:
    by_source: dict[tuple[int, str], list[int]] = {}
    for chart in charts:
        if chart.get("datasource_type") == "table" and chart.get("datasource_id") is not None:
            key = (int(chart["datasource_id"]), chart["slice_name"])
            by_source.setdefault(key, []).append(int(chart["id"]))

    mtp_v2 = TASK_TABLE in dataset_ids
    contracts = dataset_columns(mtp_v2=mtp_v2)
    groups = {}
    for slug, specs in chart_specs(mtp_v2=mtp_v2).items():
        ids: dict[str, int] = {}
        for name, table, columns, description, options in specs:
            if table in ids:
                raise RuntimeError(f"duplicate_chart_table_{slug}_{table}")
            dataset_id = dataset_ids[table]
            if columns is None:
                columns = contracts[table]
            if not columns or not set(columns).issubset(contracts[table]):
                raise RuntimeError(f"chart_columns_mismatch_{table}")
            rules = status_formatting_for(table)
            if any(rule["column"] not in columns for rule in rules):
                raise RuntimeError(f"status_column_missing_{table}")
            payload = {
                "slice_name": name,
                "description": description,
                "viz_type": "table",
                "datasource_id": dataset_id,
                "datasource_type": "table",
                "params": table_chart_params(dataset_id, columns, conditional_formatting=rules, **options),
                "query_context_generation": True,
            }
            matches = by_source.get((dataset_id, name)) or [
                chart_id
                for alias in LEGACY_CHART_NAMES.get(name, [])
                for chart_id in by_source.get((dataset_id, alias), [])
            ]
            if len(matches) > 1:
                raise RuntimeError(f"chart_ambiguous_{table}")
            if matches:
                chart_id = matches[0]
                api.request("PUT", f"/api/v1/chart/{chart_id}", json=payload)
            else:
                chart_id = int(api.request("POST", "/api/v1/chart/", json=payload)["id"])
            ids[table] = chart_id
        groups[slug] = ids
    return groups


def dashboard_payloads(
    groups: dict[str, dict[str, int]], dataset_ids: dict[str, int],
    manager_role_id: int, operator_role_id: int,
) -> list[dict[str, Any]]:
    mtp_v2 = TASK_TABLE in dataset_ids
    contracts = dataset_columns(mtp_v2=mtp_v2)

    def native_filter(
        slug: str, key: str, name: str, targets: dict[str, str], *, single: bool = False,
        newest_first: bool = False,
    ) -> dict[str, Any]:
        for table, column in targets.items():
            if table not in groups[slug] or column not in contracts[table]:
                raise RuntimeError(f"filter_target_mismatch_{key}")
        # A same-named column on another chart need not mean the same thing:
        # for example, ingestion and delivery have independent status fields.
        excluded = [cid for table, cid in groups[slug].items() if table not in targets]
        return {
            "id": f"NATIVE_FILTER-{key}",
            "controlValues": {
                "enableEmptyFilter": False,
                "defaultToFirstItem": single,
                "multiSelect": not single,
                "searchAllOptions": False,
                "sortAscending": not newest_first,
                "sortMetric": "count",
            },
            "filterType": "filter_select",
            "name": name,
            "filterState": {"label": "", "value": []},
            "targets": [
                {"datasetId": dataset_ids[table], "column": {"name": column}}
                for table, column in targets.items()
            ],
            "defaultDataMask": {
                "extraFormData": {"filters": []},
                "filterState": {"label": "", "value": []},
            },
            "cascadeParentIds": [],
            "scope": {"rootPath": ["ROOT_ID"], "excluded": excluded},
            "type": "NATIVE_FILTER",
        }

    overview = "portfolio-overview"
    history = "portfolio-history"
    detail = "object-detail"
    logs = "portfolio-logs"
    filters = {
        overview: [
            native_filter(overview, "projects", "Объекты", {
                "v_manager_object_current": "Название для фильтра",
                "v_manager_attention_current": "Название для фильтра",
                "v_manager_object_changes": "Название для фильтра",
            }),
        ],
        history: [
            native_filter(
                history, "report-week", "Неделя отчёта",
                {table: "Неделя отчёта" for table in groups[history]},
                single=True, newest_first=True,
            ),
            native_filter(history, "history-projects", "Объекты", {
                "v_manager_object_by_week": "Название для фильтра",
                "v_manager_status_block_by_week": "Название для фильтра",
            }),
        ],
        detail: [
            native_filter(
                detail, "object", "Объект",
                {table: "object_id" for table in groups[detail]}, single=True,
            ),
            native_filter(
                detail, "report-week", "Неделя отчёта",
                {table: "report_week" for table in groups[detail]},
                single=True, newest_first=True,
            ),
        ],
        logs: [
            native_filter(logs, key, label, {"v_ingest_log": column})
            for key, label, column in (
                ("log-status", "Результат", "status"),
                ("log-type", "Тип операции", "run_type"),
                ("log-day", "Дата запуска (МСК)", "started_on"),
            )
        ],
    }
    titles = {
        overview: "Общий обзор по объектам",
        history: "История статусов объектов",
        detail: "Карточка объекта",
        "portfolio-updates": "История проверок таблиц",
        logs: "Журнал загрузки",
    }
    payloads = []
    for slug, title in titles.items():
        ids = list(groups[slug].values())
        if slug == detail:
            note = (
                "Контрольные сроки и ответственные ведутся в поручениях, отдельно от писем."
                if mtp_v2 else
                "Учебные письма синтетические. Вложения и ссылки на исходные документы в учебной таблице не создавались."
            )
            position = dashboard_layout_with_markdown(
                ids, note, row_heights=[28, 54, 38, 38, 48],
            )
        else:
            position = dashboard_layout(
                ids, columns_per_row=2 if slug == history else 1,
                row_heights={overview: [36, 45, 48, 36], history: [32, 38]}.get(slug),
            )
        metadata = {
            "show_native_filters": slug in filters,
            "native_filter_configuration": filters.get(slug, []),
            "filter_scopes": {},
        }
        payloads.append({
            "dashboard_title": title,
            "slug": slug,
            "position_json": position,
            "json_metadata": json.dumps(metadata, ensure_ascii=False),
            "published": True,
            "roles": [operator_role_id if slug == logs else manager_role_id],
        })
    return payloads


def provision_dashboards(
    api: SupersetAPI, payloads: list[dict[str, Any]],
) -> dict[str, int]:
    existing = {
        row["slug"]: row["id"] for row in list_api_items(api, "/api/v1/dashboard/")
        if row.get("slug")
    }
    ids = {}
    for payload in payloads:
        slug = payload["slug"]
        if slug in existing:
            dashboard_id = existing[slug]
            api.request("PUT", f"/api/v1/dashboard/{dashboard_id}", json=payload)
        else:
            result = api.request("POST", "/api/v1/dashboard/", json=payload)
            dashboard_id = result.get("id") or result.get("result", {}).get("id")
            if dashboard_id is None:
                raise RuntimeError(f"dashboard_id_missing_{slug}")
        ids[slug] = int(dashboard_id)
    return ids


def sync_chart_links(
    api: SupersetAPI, charts: list[dict[str, Any]],
    groups: dict[str, dict[str, int]], dashboard_ids: dict[str, int],
) -> None:
    # The chart API replaces links. Reconcile only the five managed dashboards;
    # always retain links to other dashboards created in this Superset instance.
    managed = set(dashboard_ids.values())
    desired = {
        chart_id: dashboard_ids[slug]
        for slug, group in groups.items() for chart_id in group.values()
    }
    current = {
        int(chart["id"]): {int(item["id"]) for item in chart.get("dashboards") or []}
        for chart in charts
    }
    for chart_id in current.keys() | desired.keys():
        existing = current.get(chart_id, set())
        links = existing - managed
        if chart_id in desired:
            links.add(desired[chart_id])
        if links != existing:
            api.request("PUT", f"/api/v1/chart/{chart_id}", json={"dashboards": sorted(links)})


def main() -> None:
    mode = os.environ.get("SOURCE_FORMAT", "legacy").strip()
    if mode not in {"legacy", "mtp-v2"}:
        raise RuntimeError("source_format_invalid")
    api = SupersetAPI()
    api.login()
    databases = list_api_items(api, "/api/v1/database/")
    database = next((item for item in databases if item["database_name"] == "Dashboard Data"), None)
    if database is None:
        raise RuntimeError("dashboard_data_connection_missing")

    roles = {role["name"]: int(role["id"]) for role in list_api_items(api, "/api/v1/security/roles/")}
    if "Gamma" not in roles:
        raise RuntimeError("superset_gamma_role_missing")
    if "DashboardOperator" not in roles:
        raise RuntimeError("superset_operator_role_missing")

    dataset_ids = provision_datasets(api, int(database["id"]), mtp_v2=mode == "mtp-v2")
    operator_id = roles["DashboardOperator"]
    grant_operator_log_dataset_access(api, operator_id, database["database_name"], dataset_ids)
    charts = list_api_items(api, "/api/v1/chart/")
    groups = provision_charts(api, charts, dataset_ids)
    payloads = dashboard_payloads(groups, dataset_ids, roles["Gamma"], operator_id)
    ids = provision_dashboards(api, payloads)
    sync_chart_links(api, charts, groups, ids)
    print(
        f"dashboards_ready current={ids['portfolio-overview']} history={ids['portfolio-history']} "
        f"updates={ids['portfolio-updates']} logs={ids['portfolio-logs']} "
        f"detail={ids['object-detail']} datasets={len(dataset_ids)} "
        f"charts={sum(len(group) for group in groups.values())}"
    )


if __name__ == "__main__":
    main()
