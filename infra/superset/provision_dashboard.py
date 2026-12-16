from __future__ import annotations

import json
import os
import time
from typing import Any

import requests


BASE_URL = os.environ.get("SUPERSET_BASE_URL", "http://127.0.0.1:8088").rstrip("/")
USERNAME = os.environ.get("SUPERSET_LOCAL_ADMIN_USERNAME", "local-admin")
PASSWORD = os.environ["SUPERSET_LOCAL_ADMIN_PASSWORD"]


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
                        "password": PASSWORD,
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


def grant_operator_log_dataset_access(api: SupersetAPI, dataset_ids: dict[str, int]) -> None:
    roles = list_api_items(api, "/api/v1/security/roles/")
    role = next((item for item in roles if item.get("name") == "DashboardOperator"), None)
    if role is None:
        raise RuntimeError("operator_role_missing")

    resources = list_api_items(api, "/api/v1/security/permissions-resources/")

    required = []
    for table_name in (
        "v_report_readiness", "v_report_operation_log", "v_source_health", "v_ingest_log"
    ):
        dataset_id = dataset_ids[table_name]
        dataset = api.request("GET", f"/api/v1/dataset/{dataset_id}").get("result", {})
        database_name = dataset.get("database", {}).get("database_name")
        view_menu_name = f"[{database_name}].[{table_name}](id:{dataset_id})"
        permission = next(
            (
                item for item in resources
                if item.get("permission", {}).get("name") == "datasource_access"
                and item.get("view_menu", {}).get("name") == view_menu_name
            ),
            None,
        )
        if permission is None:
            raise RuntimeError(f"operator_dataset_permission_missing_{table_name}")
        required.append(permission)

    current = api.request(
        "GET", f"/api/v1/security/roles/{role['id']}/permissions/"
    ).get("result", [])
    current_names = {
        (item.get("permission_name"), item.get("view_menu_name")) for item in current
    }
    missing_ids = [
        item["id"] for item in required
        if (item["permission"]["name"], item["view_menu"]["name"]) not in current_names
    ]
    if missing_ids:
        api.request(
            "POST",
            f"/api/v1/security/roles/{role['id']}/permissions",
            json={"permission_view_menu_ids": missing_ids},
        )


def table_chart_params(
    dataset_id: int,
    columns: list[str],
    *,
    stale_column: str | None = None,
    allow_render_html: bool = False,
    include_search: bool = False,
    server_pagination: bool = False,
    page_length: int = 10,
    conditional_formatting: list[dict[str, Any]] | None = None,
) -> str:
    formatting_rules = list(conditional_formatting or [])
    if stale_column:
        formatting_rules.append(
            {
                "column": stale_column,
                "operator": "is true",
                "colorScheme": "colorError",
                "toAllRow": True,
                "toTextColor": False,
                "useGradient": False,
                "columnFormatting": "ENTIRE_ROW",
                "objectFormatting": "BACKGROUND_COLOR",
            }
        )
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
            "conditional_formatting": formatting_rules,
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


def main() -> None:
    api = SupersetAPI()
    api.login()

    databases = api.request("GET", "/api/v1/database/").get("result", [])
    database = next((item for item in databases if item.get("database_name") == "Dashboard Data"), None)
    if database is None:
        raise RuntimeError("dashboard_data_connection_missing")
    database_id = int(database["id"])

    roles = api.request("GET", "/api/v1/security/roles/").get("result", [])
    manager_role = next((role for role in roles if role.get("name") == "Gamma"), None)
    if manager_role is None:
        raise RuntimeError("superset_gamma_role_missing")
    manager_role_id = int(manager_role["id"])
    operator_role = next((role for role in roles if role.get("name") == "DashboardOperator"), None)
    if operator_role is None:
        raise RuntimeError("superset_operator_role_missing")

    dataset_specs = [
        ("v_object_current", ["title", "topic_status", "short_status", "as_of_date", "source_last_checked_at", "source_is_stale"]),
        ("v_status_block_current", ["title", "label", "value", "position"]),
        ("v_source_health", ["source_key", "last_checked_at", "last_change_observed_at", "is_stale", "problem_link_html", "source_modified_at"]),
        ("v_ingest_log", ["run_id", "started_at", "completed_at", "status", "range_count", "object_count",
                          "error_code", "run_type", "requested_week", "publication_revision", "rollback_reason", "started_on"]),
        ("v_report_readiness", ["Отчётная неделя", "Свежих источников", "Устаревших источников", "Изменились после публикации", "Срез опубликован",
                                 "Данные на дату", "Ревизия", "Объектов", "Состояние"]),
        ("v_report_operation_log", ["run_id", "operation", "status", "started_at", "completed_at", "report_week",
                                     "revision", "error_code", "smtp_attempted", "smtp_accepted", "message_id", "started_on"]),
        ("v_published_weeks", ["report_week", "as_of_date", "revision", "published_at", "object_count"]),
        ("v_object_by_week", ["report_week", "snapshot_as_of_date", "revision", "title", "topic_status", "short_status", "as_of_date"]),
        ("v_status_block_by_week", ["report_week", "snapshot_as_of_date", "revision", "title", "label", "value", "position"]),
        ("v_attention_current", ["object_id", "title", "topic_status", "short_status", "as_of_date"]),
        (
            "v_manager_source_health",
            [
                "Источник",
                "Последнее изменение",
                "Последняя проверка",
                "Состояние загрузки",
                "История проверки",
            ],
        ),
        (
            "v_manager_ingest_log",
            ["Начало проверки", "Завершение проверки", "Что проверялось", "Результат", "Пояснение"],
        ),
        (
            "v_manager_object_current",
            ["Название", "Статус", "Краткая сводка", "Название для фильтра", "object_id"],
        ),
        ("v_manager_attention_current", ["Название", "Статус", "Краткая сводка"]),
        ("v_manager_status_block_current", ["Название", "Раздел", "Описание"]),
        ("v_manager_published_weeks", ["Неделя отчёта", "Данные на дату", "Объектов"]),
        (
            "v_manager_object_by_week",
            ["Неделя отчёта", "Название", "Статус", "Краткая сводка", "Название для фильтра", "object_id"],
        ),
        ("v_manager_status_block_by_week", ["Неделя отчёта", "Название", "Раздел", "Описание"]),
        ("v_manager_object_changes", ["Название", "Признак", "Новое значение", "Предыдущее значение"]),
        (
            "v_manager_object_detail_by_week",
            ["report_week", "Неделя отчёта", "object_id", "Название", "Статус", "Краткая сводка", "Основание", "Краткое описание", "Данные на дату"],
        ),
        (
            "v_manager_status_detail_by_week",
            ["report_week", "object_id", "Название", "Раздел", "Описание", "position"],
        ),
        (
            "v_manager_object_changes_by_week",
            ["report_week", "object_id", "Название", "Признак", "Новое значение", "Предыдущее значение"],
        ),
        (
            "v_manager_mail_detail_by_week",
            [
                "report_week", "object_id", "Объект", "Направление", "№", "Дата",
                "Отправитель", "Адресат", "Содержание", "Контрольный срок",
                "Статус / комментарий", "Раздел", "position",
            ],
        ),
    ]
    datasets = list_api_items(api, "/api/v1/dataset/")
    dataset_ids: dict[str, int] = {}
    for table_name, required_columns in dataset_specs:
        dataset = next(
            (
                item
                for item in datasets
                if item.get("table_name") == table_name and item.get("schema") == "public"
            ),
            None,
        )
        if dataset is None:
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
            dataset_id = int(dataset["id"])
        api.request("PUT", f"/api/v1/dataset/{dataset_id}/refresh", json={})
        detail = api.request("GET", f"/api/v1/dataset/{dataset_id}").get("result", {})
        actual_columns = {column.get("column_name") for column in detail.get("columns", [])}
        if not set(required_columns).issubset(actual_columns):
            raise RuntimeError(f"dataset_columns_mismatch_{table_name}")
        dataset_ids[table_name] = dataset_id

    grant_operator_log_dataset_access(api, dataset_ids)

    status_formatting = [
        {
            "column": "Статус",
            "operator": "==",
            "value": "Требует внимания",
            "colorScheme": "colorError",
            "toAllRow": True,
            "toTextColor": False,
            "useGradient": False,
            "columnFormatting": "ENTIRE_ROW",
            "objectFormatting": "BACKGROUND_COLOR",
        },
        {
            "column": "Статус",
            "operator": "==",
            "value": "Не требует внимания",
            "colorScheme": "colorSuccess",
            "toAllRow": True,
            "toTextColor": False,
            "useGradient": False,
            "columnFormatting": "ENTIRE_ROW",
            "objectFormatting": "BACKGROUND_COLOR",
        },
    ]
    chart_specs = [
        (
            "Объекты, требующие внимания",
            "v_manager_attention_current",
            ["Название", "Статус", "Краткая сводка"],
            "Объекты, по которым нужна реакция. Если таких нет, это поясняется в краткой сводке.",
            {"conditional_formatting": status_formatting, "page_length": 3},
        ),
        (
            "Статусы объектов",
            "v_manager_object_current",
            ["Название", "Статус", "Краткая сводка"],
            "Текущий статус каждого объекта.",
            {"conditional_formatting": status_formatting, "page_length": 5, "allow_render_html": True},
        ),
        (
            "Изменения на объектах",
            "v_manager_object_changes",
            ["Название", "Признак", "Новое значение", "Предыдущее значение"],
            "Изменения, обнаруженные после предыдущей успешной загрузки. Первичная загрузка не считается изменением.",
            {"page_length": 5},
        ),
        (
            "Свежесть данных",
            "v_manager_source_health",
            dataset_specs[8][1],
            "Показывает время последнего изменения таблицы в Google Drive и время последнего успешного чтения.",
            {"allow_render_html": True, "include_search": False, "page_length": 5},
        ),
    ]
    charts = list_api_items(api, "/api/v1/chart/")
    chart_ids: list[int] = []
    legacy_chart_names = {
        "Объекты, требующие внимания": ["Проекты, которым нужно внимание", "Требуют внимания"],
        "Статусы объектов": ["Статусы проектов", "Объекты портфеля"],
        "Свежесть данных": ["Статус обновления таблиц", "Обновление таблиц", "Обновление данных"],
        "История проверок таблиц": ["История обновления данных"],
    }
    for name, table_name, columns, description, chart_options in chart_specs:
        chart = next(
            (item for item in charts if item.get("slice_name") == name),
            None,
        )
        if chart is None and name in legacy_chart_names:
            chart = next(
                (
                    item
                    for item in charts
                    if item.get("slice_name") in legacy_chart_names[name]
                ),
                None,
            )
        chart_payload = {
            "slice_name": name,
            "description": description,
            "viz_type": "table",
            "datasource_id": dataset_ids[table_name],
            "datasource_type": "table",
            "params": table_chart_params(dataset_ids[table_name], columns, **chart_options),
            "query_context_generation": True,
        }
        if chart is None:
            created = api.request(
                "POST",
                "/api/v1/chart/",
                json=chart_payload,
            )
            chart_id = int(created["id"])
        else:
            chart_id = int(chart["id"])
            api.request("PUT", f"/api/v1/chart/{chart_id}", json=chart_payload)
        chart_ids.append(chart_id)

    position_json = dashboard_layout(
        chart_ids, columns_per_row=1, row_heights=[36, 45, 48, 36]
    )
    project_filter = {
        "id": "NATIVE_FILTER-projects",
        "controlValues": {
            "enableEmptyFilter": False,
            "defaultToFirstItem": False,
            "multiSelect": True,
            "searchAllOptions": False,
            "sortAscending": True,
            "sortMetric": "count",
        },
        "filterType": "filter_select",
        "name": "Объекты",
        "filterState": {"label": "", "value": []},
        "targets": [
            {"datasetId": dataset_ids["v_manager_object_current"], "column": {"name": "Название для фильтра"}},
            {"datasetId": dataset_ids["v_manager_attention_current"], "column": {"name": "Название"}},
            {"datasetId": dataset_ids["v_manager_object_changes"], "column": {"name": "Название"}},
        ],
        "defaultDataMask": {
            "extraFormData": {"filters": []},
            "filterState": {"label": "", "value": []},
        },
        "cascadeParentIds": [],
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "type": "NATIVE_FILTER",
    }
    json_metadata = json.dumps(
        {
            "show_native_filters": True,
            "native_filter_configuration": [project_filter],
            "filter_scopes": {},
        },
        ensure_ascii=False,
    )
    dashboard_payload = {
        "dashboard_title": "Общий обзор по объектам",
        "slug": "portfolio-overview",
        "position_json": position_json,
        "json_metadata": json_metadata,
        "published": True,
        "roles": [manager_role_id],
    }
    dashboards = list_api_items(api, "/api/v1/dashboard/")
    dashboard = next(
        (item for item in dashboards if item.get("slug") == dashboard_payload["slug"]), None
    )
    if dashboard is None:
        dashboard = api.request("POST", "/api/v1/dashboard/", json=dashboard_payload)
    else:
        dashboard = api.request(
            "PUT", f"/api/v1/dashboard/{dashboard['id']}", json=dashboard_payload
        )
    dashboard_id = dashboard.get("id") or dashboard.get("result", {}).get("id")
    if dashboard_id is None:
        raise RuntimeError("dashboard_id_missing")
    for chart_id in chart_ids:
        api.request(
            "PUT",
            f"/api/v1/chart/{chart_id}",
            json={"dashboards": [int(dashboard_id)]},
        )
    for chart in list_api_items(api, "/api/v1/chart/"):
        chart_id = int(chart["id"])
        linked_dashboard_ids = {
            int(item["id"]) for item in chart.get("dashboards", []) if item.get("id") is not None
        }
        if int(dashboard_id) in linked_dashboard_ids and chart_id not in chart_ids:
            api.request(
                "PUT",
                f"/api/v1/chart/{chart_id}",
                json={"dashboards": sorted(linked_dashboard_ids - {int(dashboard_id)})},
            )

    history_chart_specs = [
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
            {},
        ),
    ]
    charts = list_api_items(api, "/api/v1/chart/")
    history_chart_ids: list[int] = []
    history_legacy_chart_names = {
        "Отчёты за прошлые недели": ["Доступные недели"],
        "Объекты за выбранную неделю": ["Проекты за выбранную неделю", "Объекты по неделе"],
        "Подробности по объектам за неделю": ["Подробности по проектам за неделю", "Блоки статусов по неделе"],
    }
    for name, table_name, columns, description, chart_options in history_chart_specs:
        chart = next(
            (
                item
                for item in charts
                if item.get("slice_name")
                in [name, *history_legacy_chart_names.get(name, [])]
            ),
            None,
        )
        chart_payload = {
            "slice_name": name,
            "description": description,
            "viz_type": "table",
            "datasource_id": dataset_ids[table_name],
            "datasource_type": "table",
            "params": table_chart_params(
                dataset_ids[table_name], columns, **chart_options
            ),
            "query_context_generation": True,
        }
        if chart is None:
            created = api.request("POST", "/api/v1/chart/", json=chart_payload)
            chart_id = int(created["id"])
        else:
            chart_id = int(chart["id"])
            api.request("PUT", f"/api/v1/chart/{chart_id}", json=chart_payload)
        history_chart_ids.append(chart_id)

    week_filter = {
        "id": "NATIVE_FILTER-report-week",
        "controlValues": {
            "enableEmptyFilter": False,
            "defaultToFirstItem": True,
            "multiSelect": False,
            "searchAllOptions": False,
            "sortAscending": False,
            "sortMetric": "count",
        },
        "filterType": "filter_select",
        "name": "Неделя отчёта",
        "filterState": {"label": "", "value": []},
        "targets": [
            {"datasetId": dataset_ids[table_name], "column": {"name": "Неделя отчёта"}}
            for table_name in (
                "v_manager_published_weeks",
                "v_manager_object_by_week",
                "v_manager_status_block_by_week",
            )
        ],
        "defaultDataMask": {
            "extraFormData": {"filters": []},
            "filterState": {"label": "", "value": []},
        },
        "cascadeParentIds": [],
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "type": "NATIVE_FILTER",
    }
    history_project_filter = {
        "id": "NATIVE_FILTER-history-projects",
        "controlValues": {
            "enableEmptyFilter": False,
            "defaultToFirstItem": False,
            "multiSelect": True,
            "searchAllOptions": False,
            "sortAscending": True,
            "sortMetric": "count",
        },
        "filterType": "filter_select",
        "name": "Объекты",
        "filterState": {"label": "", "value": []},
        "targets": [
            {"datasetId": dataset_ids["v_manager_object_by_week"], "column": {"name": "Название для фильтра"}},
            {"datasetId": dataset_ids["v_manager_status_block_by_week"], "column": {"name": "Название"}},
        ],
        "defaultDataMask": {
            "extraFormData": {"filters": []},
            "filterState": {"label": "", "value": []},
        },
        "cascadeParentIds": [],
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "type": "NATIVE_FILTER",
    }
    history_payload = {
        "dashboard_title": "История статусов объектов",
        "slug": "portfolio-history",
        "position_json": dashboard_layout(
            history_chart_ids, columns_per_row=2, row_heights=[32, 38]
        ),
        "json_metadata": json.dumps(
            {
                "show_native_filters": True,
                "native_filter_configuration": [week_filter, history_project_filter],
                "filter_scopes": {},
            },
            ensure_ascii=False,
        ),
        "published": True,
        "roles": [manager_role_id],
    }
    dashboards = list_api_items(api, "/api/v1/dashboard/")
    history_dashboard = next(
        (item for item in dashboards if item.get("slug") == history_payload["slug"]), None
    )
    if history_dashboard is None:
        history_dashboard = api.request("POST", "/api/v1/dashboard/", json=history_payload)
    else:
        history_dashboard = api.request(
            "PUT", f"/api/v1/dashboard/{history_dashboard['id']}", json=history_payload
        )
    history_dashboard_id = history_dashboard.get("id") or history_dashboard.get("result", {}).get("id")
    if history_dashboard_id is None:
        raise RuntimeError("history_dashboard_id_missing")
    for chart_id in history_chart_ids:
        api.request(
            "PUT",
            f"/api/v1/chart/{chart_id}",
            json={"dashboards": [int(history_dashboard_id)]},
        )

    detail_chart_specs = [
        (
            "Сводка по объекту",
            "v_manager_object_detail_by_week",
            ["Неделя отчёта", "Название", "Статус", "Краткая сводка", "Основание", "Краткое описание", "Данные на дату"],
            "Основные сведения по объекту за выбранную неделю.",
            {"page_length": 1},
        ),
        (
            "Рабочие блоки объекта",
            "v_manager_status_detail_by_week",
            ["Раздел", "Описание"],
            "Рабочие разделы и сведения из статусной таблицы.",
            {"page_length": 20},
        ),
        (
            "Что изменилось на объекте",
            "v_manager_object_changes_by_week",
            ["Признак", "Новое значение", "Предыдущее значение"],
            "Сравнение с непосредственно предыдущей опубликованной календарной неделей.",
            {"page_length": 10},
        ),
        (
            "Письма и документы",
            "v_manager_mail_detail_by_week",
            [
                "Направление", "№", "Дата", "Отправитель", "Адресат", "Содержание",
                "Контрольный срок", "Статус / комментарий", "Раздел",
            ],
            "Входящие и исходящие письма, связанные с выбранным объектом и неделей.",
            {"page_length": 10},
        ),
    ]
    charts = list_api_items(api, "/api/v1/chart/")
    detail_chart_ids: list[int] = []
    for name, table_name, columns, description, chart_options in detail_chart_specs:
        chart = next((item for item in charts if item.get("slice_name") == name), None)
        chart_payload = {
            "slice_name": name,
            "description": description,
            "viz_type": "table",
            "datasource_id": dataset_ids[table_name],
            "datasource_type": "table",
            "params": table_chart_params(dataset_ids[table_name], columns, **chart_options),
            "query_context_generation": True,
        }
        if chart is None:
            created = api.request("POST", "/api/v1/chart/", json=chart_payload)
            chart_id = int(created["id"])
        else:
            chart_id = int(chart["id"])
            api.request("PUT", f"/api/v1/chart/{chart_id}", json=chart_payload)
        detail_chart_ids.append(chart_id)

    object_filter = {
        "id": "NATIVE_FILTER-object",
        "controlValues": {
            "enableEmptyFilter": False,
            "defaultToFirstItem": True,
            "multiSelect": False,
            "searchAllOptions": False,
            "sortAscending": True,
            "sortMetric": "count",
        },
        "filterType": "filter_select",
        "name": "Объект",
        "filterState": {"label": "", "value": []},
        "targets": [
            {"datasetId": dataset_ids[table_name], "column": {"name": "object_id"}}
            for table_name in (
                "v_manager_object_detail_by_week",
                "v_manager_status_detail_by_week",
                "v_manager_object_changes_by_week",
                "v_manager_mail_detail_by_week",
            )
        ],
        "defaultDataMask": {
            "extraFormData": {"filters": []},
            "filterState": {"label": "", "value": []},
        },
        "cascadeParentIds": [],
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "type": "NATIVE_FILTER",
    }
    detail_week_filter = {
        "id": "NATIVE_FILTER-report-week",
        "controlValues": {
            "enableEmptyFilter": False,
            "defaultToFirstItem": True,
            "multiSelect": False,
            "searchAllOptions": False,
            "sortAscending": False,
            "sortMetric": "count",
        },
        "filterType": "filter_select",
        "name": "Неделя отчёта",
        "filterState": {"label": "", "value": []},
        "targets": [
            {"datasetId": dataset_ids[table_name], "column": {"name": "report_week"}}
            for table_name in (
                "v_manager_object_detail_by_week",
                "v_manager_status_detail_by_week",
                "v_manager_object_changes_by_week",
                "v_manager_mail_detail_by_week",
            )
        ],
        "defaultDataMask": {
            "extraFormData": {"filters": []},
            "filterState": {"label": "", "value": []},
        },
        "cascadeParentIds": [],
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "type": "NATIVE_FILTER",
    }
    detail_payload = {
        "dashboard_title": "Карточка объекта",
        "slug": "object-detail",
        "position_json": dashboard_layout_with_markdown(
            detail_chart_ids,
            "Учебные письма синтетические. Вложения и ссылки на исходные документы в учебной таблице не создавались.",
            row_heights=[28, 54, 38, 38],
        ),
        "json_metadata": json.dumps(
            {
                "show_native_filters": True,
                "native_filter_configuration": [object_filter, detail_week_filter],
                "filter_scopes": {},
            },
            ensure_ascii=False,
        ),
        "published": True,
        "roles": [manager_role_id],
    }
    dashboards = list_api_items(api, "/api/v1/dashboard/")
    detail_dashboard = next(
        (item for item in dashboards if item.get("slug") == detail_payload["slug"]), None
    )
    if detail_dashboard is None:
        detail_dashboard = api.request("POST", "/api/v1/dashboard/", json=detail_payload)
    else:
        detail_dashboard = api.request(
            "PUT", f"/api/v1/dashboard/{detail_dashboard['id']}", json=detail_payload
        )
    detail_dashboard_id = detail_dashboard.get("id") or detail_dashboard.get("result", {}).get("id")
    if detail_dashboard_id is None:
        raise RuntimeError("object_detail_dashboard_id_missing")
    for chart_id in detail_chart_ids:
        api.request(
            "PUT",
            f"/api/v1/chart/{chart_id}",
            json={"dashboards": [int(detail_dashboard_id)]},
        )

    update_chart_name = "История проверок таблиц"
    update_chart_columns = dataset_specs[9][1]
    charts = list_api_items(api, "/api/v1/chart/")
    update_chart = next(
        (item for item in charts if item.get("slice_name") == update_chart_name),
        None,
    )
    if update_chart is None:
        update_chart = next(
            (
                item
                for item in charts
                if item.get("slice_name") in legacy_chart_names[update_chart_name]
            ),
            None,
        )
    update_chart_payload = {
        "slice_name": update_chart_name,
        "description": "Краткий журнал результата обновлений без технических кодов ошибок.",
        "viz_type": "table",
        "datasource_id": dataset_ids["v_manager_ingest_log"],
        "datasource_type": "table",
        "params": table_chart_params(
            dataset_ids["v_manager_ingest_log"],
            update_chart_columns,
            include_search=False,
        ),
        "query_context_generation": True,
    }
    if update_chart is None:
        created = api.request("POST", "/api/v1/chart/", json=update_chart_payload)
        update_chart_id = int(created["id"])
    else:
        update_chart_id = int(update_chart["id"])
        api.request("PUT", f"/api/v1/chart/{update_chart_id}", json=update_chart_payload)
    update_dashboard_payload = {
        "dashboard_title": "История проверок таблиц",
        "slug": "portfolio-updates",
        "position_json": dashboard_layout([update_chart_id], columns_per_row=1),
        "json_metadata": json.dumps(
            {"show_native_filters": False, "native_filter_configuration": []},
            ensure_ascii=False,
        ),
        "published": True,
        "roles": [manager_role_id],
    }
    dashboards = list_api_items(api, "/api/v1/dashboard/")
    update_dashboard = next(
        (item for item in dashboards if item.get("slug") == update_dashboard_payload["slug"]),
        None,
    )
    if update_dashboard is None:
        update_dashboard = api.request(
            "POST", "/api/v1/dashboard/", json=update_dashboard_payload
        )
    else:
        update_dashboard = api.request(
            "PUT",
            f"/api/v1/dashboard/{update_dashboard['id']}",
            json=update_dashboard_payload,
        )
    update_dashboard_id = update_dashboard.get("id") or update_dashboard.get("result", {}).get("id")
    if update_dashboard_id is None:
        raise RuntimeError("update_dashboard_id_missing")
    api.request(
        "PUT",
        f"/api/v1/chart/{update_chart_id}",
        json={"dashboards": [int(update_dashboard_id)]},
    )

    log_chart_name = "Журнал проблем загрузки"
    health_chart_name = "Свежесть источников"
    health_columns = dataset_specs[2][1]
    charts = list_api_items(api, "/api/v1/chart/")
    health_chart = next(
        (item for item in charts if item.get("slice_name") == health_chart_name),
        None,
    )
    health_chart_payload = {
        "slice_name": health_chart_name,
        "description": "Техническое состояние подключённых источников и переход к полному журналу.",
        "viz_type": "table",
        "datasource_id": dataset_ids["v_source_health"],
        "datasource_type": "table",
        "params": table_chart_params(
            dataset_ids["v_source_health"],
            health_columns,
            stale_column="is_stale",
            allow_render_html=True,
        ),
        "query_context_generation": True,
    }
    if health_chart is None:
        created = api.request("POST", "/api/v1/chart/", json=health_chart_payload)
        health_chart_id = int(created["id"])
    else:
        health_chart_id = int(health_chart["id"])
        api.request("PUT", f"/api/v1/chart/{health_chart_id}", json=health_chart_payload)

    log_columns = [
        "run_id",
        "started_at",
        "completed_at",
        "status",
        "run_type",
        "requested_week",
        "publication_revision",
        "rollback_reason",
        "range_count",
        "object_count",
        "error_code",
    ]
    charts = list_api_items(api, "/api/v1/chart/")
    log_chart = next((item for item in charts if item.get("slice_name") == log_chart_name), None)
    log_chart_payload = {
        "slice_name": log_chart_name,
        "description": "Оперативные попытки опроса и публикации недельных срезов.",
        "viz_type": "table",
        "datasource_id": dataset_ids["v_ingest_log"],
        "datasource_type": "table",
        "params": table_chart_params(
            dataset_ids["v_ingest_log"],
            log_columns,
            include_search=True,
            server_pagination=True,
            page_length=20,
        ),
        "query_context_generation": True,
    }
    if log_chart is None:
        created = api.request("POST", "/api/v1/chart/", json=log_chart_payload)
        log_chart_id = int(created["id"])
    else:
        log_chart_id = int(log_chart["id"])
        api.request("PUT", f"/api/v1/chart/{log_chart_id}", json=log_chart_payload)

    report_readiness_name = "Готовность отчёта"
    charts = list_api_items(api, "/api/v1/chart/")
    report_readiness_chart = next(
        (item for item in charts if item.get("slice_name") == report_readiness_name), None
    )
    report_readiness_payload = {
        "slice_name": report_readiness_name,
        "description": "Свежесть источников и публикация среза за текущую неделю.",
        "viz_type": "table",
        "datasource_id": dataset_ids["v_report_readiness"],
        "datasource_type": "table",
        "params": table_chart_params(
            dataset_ids["v_report_readiness"],
            ["Отчётная неделя", "Свежих источников", "Устаревших источников", "Изменились после публикации", "Срез опубликован",
             "Данные на дату", "Ревизия", "Объектов", "Состояние"],
        ),
        "query_context_generation": True,
    }
    if report_readiness_chart is None:
        created = api.request("POST", "/api/v1/chart/", json=report_readiness_payload)
        report_readiness_chart_id = int(created["id"])
    else:
        report_readiness_chart_id = int(report_readiness_chart["id"])
        api.request("PUT", f"/api/v1/chart/{report_readiness_chart_id}", json=report_readiness_payload)

    report_log_name = "История отчётной почты"
    charts = list_api_items(api, "/api/v1/chart/")
    report_log_chart = next((item for item in charts if item.get("slice_name") == report_log_name), None)
    report_log_columns = [
        "run_id", "operation", "status", "started_at", "completed_at", "report_week",
        "revision", "error_code", "smtp_attempted", "smtp_accepted", "message_id",
    ]
    report_log_payload = {
        "slice_name": report_log_name,
        "description": "Результаты предварительных проверок и попыток отправки PDF-отчётов.",
        "viz_type": "table",
        "datasource_id": dataset_ids["v_report_operation_log"],
        "datasource_type": "table",
        "params": table_chart_params(
            dataset_ids["v_report_operation_log"], report_log_columns,
            include_search=True, server_pagination=True, page_length=20,
        ),
        "query_context_generation": True,
    }
    if report_log_chart is None:
        created = api.request("POST", "/api/v1/chart/", json=report_log_payload)
        report_log_chart_id = int(created["id"])
    else:
        report_log_chart_id = int(report_log_chart["id"])
        api.request("PUT", f"/api/v1/chart/{report_log_chart_id}", json=report_log_payload)

    log_filters = []
    for filter_id, name, column in (
        ("NATIVE_FILTER-log-status", "Результат", "status"),
        ("NATIVE_FILTER-log-type", "Тип операции", "run_type"),
        ("NATIVE_FILTER-log-day", "Дата запуска (МСК)", "started_on"),
    ):
        log_filters.append(
            {
                "id": filter_id,
                "controlValues": {
                    "enableEmptyFilter": False,
                    "defaultToFirstItem": False,
                    "multiSelect": True,
                    "searchAllOptions": False,
                    "sortAscending": True,
                    "sortMetric": "count",
                },
                "filterType": "filter_select",
                "name": name,
                "filterState": {"label": "", "value": []},
                "targets": [
                    {"datasetId": dataset_ids["v_ingest_log"], "column": {"name": column}}
                ],
                "defaultDataMask": {
                    "extraFormData": {"filters": []},
                    "filterState": {"label": "", "value": []},
                },
                "cascadeParentIds": [],
                "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
                "type": "NATIVE_FILTER",
            }
        )
    log_dashboard_payload = {
        "dashboard_title": "Журнал загрузки",
        "slug": "portfolio-logs",
        "position_json": dashboard_layout(
            [report_readiness_chart_id, health_chart_id, log_chart_id, report_log_chart_id],
            columns_per_row=1,
        ),
        "json_metadata": json.dumps(
            {
                "show_native_filters": True,
                "native_filter_configuration": log_filters,
                "filter_scopes": {},
            },
            ensure_ascii=False,
        ),
        "published": True,
        "roles": [int(operator_role["id"])],
    }
    dashboards = list_api_items(api, "/api/v1/dashboard/")
    log_dashboard = next(
        (item for item in dashboards if item.get("slug") == log_dashboard_payload["slug"]), None
    )
    if log_dashboard is None:
        log_dashboard = api.request("POST", "/api/v1/dashboard/", json=log_dashboard_payload)
    else:
        log_dashboard = api.request(
            "PUT", f"/api/v1/dashboard/{log_dashboard['id']}", json=log_dashboard_payload
        )
    log_dashboard_id = log_dashboard.get("id") or log_dashboard.get("result", {}).get("id")
    if log_dashboard_id is None:
        raise RuntimeError("log_dashboard_id_missing")
    for chart_id in (report_readiness_chart_id, health_chart_id, log_chart_id, report_log_chart_id):
        api.request(
            "PUT",
            f"/api/v1/chart/{chart_id}",
            json={"dashboards": [int(log_dashboard_id)]},
        )
    print(
        f"dashboards_ready current={dashboard_id} history={history_dashboard_id} "
        f"updates={update_dashboard_id} logs={log_dashboard_id} "
        f"datasets={len(dataset_ids)} "
        f"charts={len(chart_ids) + len(history_chart_ids) + 5}"
    )


if __name__ == "__main__":
    main()
