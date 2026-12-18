"""Offline regression checks for the Superset REST payloads; no credentials required."""

import json
import unittest
from unittest.mock import Mock, call, patch

import provision_dashboard as provision


# Assert the product contract independently of the declaration order and server IDs.
EXPECTED = {
    "portfolio-overview": {
        "Объекты, требующие внимания": "v_manager_attention_current",
        "Статусы объектов": "v_manager_object_current",
        "Изменения на объектах": "v_manager_object_changes",
        "Свежесть данных": "v_manager_source_health",
    },
    "portfolio-history": {
        "Отчёты за прошлые недели": "v_manager_published_weeks",
        "Объекты за выбранную неделю": "v_manager_object_by_week",
        "Подробности по объектам за неделю": "v_manager_status_block_by_week",
    },
    "object-detail": {
        "Сводка по объекту": "v_manager_object_detail_by_week",
        "Рабочие блоки объекта": "v_manager_status_detail_by_week",
        "Что изменилось на объекте": "v_manager_object_changes_by_week",
        "Письма и документы": "v_manager_mail_detail_by_week",
    },
    "portfolio-updates": {"История проверок таблиц": "v_manager_ingest_log"},
    "portfolio-logs": {
        "Готовность отчёта": "v_report_readiness",
        "Свежесть источников": "v_source_health",
        "Журнал проблем загрузки": "v_ingest_log",
        "История отчётной почты": "v_report_operation_log",
    },
}
LINK_TABLES = {
    "v_manager_attention_current", "v_manager_object_current", "v_manager_object_changes",
    "v_manager_object_by_week", "v_manager_status_block_by_week", "v_manager_object_detail_by_week",
    "v_manager_status_detail_by_week", "v_manager_object_changes_by_week", "v_manager_mail_detail_by_week",
}
TASK_VIEW = "v_manager_task_by_week"
TASK_CHART = "Поручения по объекту"
TASK_COLUMNS = [
    "Поручение", "Ответственный", "Контрольный срок", "Состояние", "Оценка срока",
    "Тип", "Начато", "Закрыто", "Примечание",
]


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.ids = {table: i for i, table in enumerate(reversed(provision.DATASET_COLUMNS), 100)}

    def test_chart_columns_roles_and_filter_scope(self):
        self.api.request.side_effect = ({"id": i} for i in range(41, 57))
        groups = provision.provision_charts(self.api, [], self.ids)
        charts = {i: c.kwargs["json"] for i, c in enumerate(self.api.request.call_args_list, 41)}
        self.assertEqual(len(charts), 16)
        payloads = provision.dashboard_payloads(groups, self.ids, 7, 9)
        self.assertEqual({p["slug"] for p in payloads}, set(EXPECTED))
        for dashboard in payloads:
            slug = dashboard["slug"]
            self.assertEqual(dashboard["roles"], [9 if slug == "portfolio-logs" else 7])
            layout = json.loads(dashboard["position_json"])
            chart_ids = [v["meta"]["chartId"] for v in layout.values() if v["type"] == "CHART"]
            self.assertEqual([charts[i]["slice_name"] for i in chart_ids], list(EXPECTED[slug]))
            for i in chart_ids:
                payload = charts[i]
                table = EXPECTED[slug][payload["slice_name"]]
                self.assertEqual(payload["datasource_id"], self.ids[table])
                params = json.loads(payload["params"])
                self.assertEqual(params["datasource"], f"{self.ids[table]}__table")
                columns = params["all_columns"]
                self.assertTrue(columns)
                self.assertLessEqual(set(columns), set(provision.DATASET_COLUMNS[table]))
                if table in LINK_TABLES:
                    self.assertTrue(params["allow_render_html"], table)
                    self.assertIn("Объект" if table == "v_manager_mail_detail_by_week" else "Название", columns)
                    self.assertNotIn("Название для фильтра", columns)
                for rule in params["conditional_formatting"]:
                    self.assertIn(rule["column"], columns)
                if table == "v_manager_source_health":
                    self.assertEqual(columns, [
                        "Источник", "Последнее изменение", "Последняя проверка",
                        "Состояние загрузки", "История проверки",
                    ])
                if table == "v_manager_ingest_log":
                    self.assertEqual(columns, [
                        "Начало проверки", "Завершение проверки", "Что проверялось",
                        "Результат", "Пояснение",
                    ])

            filters = json.loads(dashboard["json_metadata"])["native_filter_configuration"]
            for native_filter in filters:
                if native_filter["id"] in {"NATIVE_FILTER-projects", "NATIVE_FILTER-history-projects"}:
                    self.assertEqual(
                        {target["column"]["name"] for target in native_filter["targets"]},
                        {"Название для фильтра"},
                    )
                included = set(chart_ids) - set(native_filter["scope"]["excluded"])
                self.assertEqual(
                    {charts[i]["datasource_id"] for i in included},
                    {target["datasetId"] for target in native_filter["targets"]},
                )
                if slug == "portfolio-logs":
                    self.assertEqual(included, {groups[slug]["v_ingest_log"]})

    def test_dataset_reuse_checks_database_and_ignores_virtual_datasets(self):
        table = "v_source_health"
        base = {"schema": "public", "table_name": table, "database": {"id": 5}}
        catalog = [
            {**base, "id": 1, "database": {"id": 9}},
            {**base, "id": 2, "sql": "SELECT 1"},
            {**base, "id": 3},
        ]
        self.api.request.side_effect = [
            {"count": 3, "result": catalog}, {}, {"result": {"columns": []}},
        ]
        with patch.object(provision, "DATASET_COLUMNS", {table: ["is_stale"]}):
            with self.assertRaisesRegex(RuntimeError, "dataset_columns_mismatch_v_source_health"):
                provision.provision_datasets(self.api, 5)
        self.assertEqual(self.api.request.call_args_list[1], call("PUT", "/api/v1/dataset/3/refresh", json={}))

    def test_task_dataset_is_registered_only_in_mtp_v2(self):
        # Isolate the opt-in dataset while exercising real API payload logic.
        columns = [
            "report_week", "task_id", "object_id", "mail_id", "Объект",
            "В портфеле", *TASK_COLUMNS,
        ]
        with patch.object(provision, "DATASET_COLUMNS", {}):
            self.api.request.return_value = {"count": 0, "result": []}
            self.assertEqual(provision.provision_datasets(self.api, 5), {})
            self.api.request.assert_called_once()
            self.api.request.reset_mock()
            self.api.request.side_effect = [
                {"count": 0, "result": []}, {"id": 88}, {},
                {"result": {"columns": [{"column_name": name} for name in columns]}},
            ]
            self.assertEqual(provision.provision_datasets(self.api, 5, mtp_v2=True), {TASK_VIEW: 88})
            self.assertEqual(self.api.request.call_args_list[1], call(
                "POST", "/api/v1/dataset/",
                json={"database": 5, "schema": "public", "table_name": TASK_VIEW, "normalize_columns": True},
            ))

    def test_mtp_v2_task_chart_uses_manager_detail_and_both_filters(self):
        ids = {**self.ids, TASK_VIEW: 88}
        self.api.request.side_effect = ({"id": i} for i in range(41, 58))
        groups = provision.provision_charts(self.api, [], ids)
        self.assertEqual(sum(len(group) for group in groups.values()), 17)
        task_id = groups["object-detail"][TASK_VIEW]
        chart = self.api.request.call_args_list[task_id - 41].kwargs["json"]
        self.assertEqual(chart["slice_name"], TASK_CHART)
        self.assertEqual(chart["datasource_id"], 88)
        table = json.loads(chart["params"])
        self.assertEqual(table["all_columns"], TASK_COLUMNS)
        self.assertFalse(table["allow_render_html"])

        dashboards = provision.dashboard_payloads(groups, ids, 7, 9)
        self.assertEqual(len(dashboards), 5)
        detail = next(dashboard for dashboard in dashboards if dashboard["slug"] == "object-detail")
        self.assertEqual(detail["roles"], [7])
        layout = json.loads(detail["position_json"])
        self.assertEqual(layout[f"CHART-{task_id}"]["meta"]["width"], 12)
        filters = json.loads(detail["json_metadata"])["native_filter_configuration"]
        filter_columns = {"NATIVE_FILTER-object": "object_id", "NATIVE_FILTER-report-week": "report_week"}
        self.assertEqual({f["id"] for f in filters}, set(filter_columns))
        for native_filter in filters:
            self.assertNotIn(task_id, native_filter["scope"]["excluded"])
            self.assertIn(
                {"datasetId": 88, "column": {"name": filter_columns[native_filter["id"]]}},
                native_filter["targets"],
            )

    def test_chart_uses_matching_dataset_and_migrates_an_alias_in_place(self):
        table = "v_manager_source_health"
        spec = ("Свежесть данных", table, None, "Описание", {})
        catalog = [
            {"id": 10, "slice_name": spec[0], "datasource_type": "table", "datasource_id": 1},
            {"id": 20, "slice_name": "Обновление данных", "datasource_type": "table",
             "datasource_id": self.ids[table]},
        ]
        with patch.object(provision, "chart_specs", return_value={"example": [spec]}):
            groups = provision.provision_charts(self.api, catalog, self.ids)
        self.assertEqual(groups, {"example": {table: 20}})
        self.assertEqual(self.api.request.call_args.args, ("PUT", "/api/v1/chart/20"))

    def test_reconcile_preserves_external_links_and_skips_unchanged_ones(self):
        charts = [
            {"id": 41, "dashboards": [{"id": 3}, {"id": 11}]},
            {"id": 42, "dashboards": [{"id": 5}, {"id": 11}]},
            {"id": 43, "dashboards": [{"id": 11}]},
        ]
        groups = {"overview": {"current": 41, "health": 42}}
        provision.sync_chart_links(self.api, charts, groups, {"overview": 5, "old": 3})
        self.api.request.assert_called_once_with("PUT", "/api/v1/chart/41", json={"dashboards": [5, 11]})

    def test_invalid_chart_spec_fails_instead_of_silently_overwriting(self):
        table = "v_manager_source_health"
        spec = ("Свежесть данных", table, None, "Описание", {})
        bad_column = ("Свежесть данных", table, ["report_week"], "Описание", {})
        for specs, reason in (([bad_column], "chart_columns_mismatch"),
                              ([spec, spec], "duplicate_chart_table")):
            with self.subTest(reason=reason):
                self.api.request.return_value = {"id": 41}
                with patch.object(provision, "chart_specs", return_value={"example": specs}):
                    with self.assertRaisesRegex(RuntimeError, reason):
                        provision.provision_charts(self.api, [], self.ids)

    def test_repeat_run_reads_each_catalog_once_without_recreating_objects(self):
        for mtp_v2 in (False, True):
            with self.subTest(mtp_v2=mtp_v2):
                self.assert_repeat_run(mtp_v2)

    def assert_repeat_run(self, mtp_v2):
        expected, ids = EXPECTED, self.ids
        if mtp_v2:
            expected = {**expected, "object-detail": {**expected["object-detail"], TASK_CHART: TASK_VIEW}}
            ids = {**ids, TASK_VIEW: 88}
        dashboards = [{"id": i, "slug": slug} for i, slug in enumerate(expected, 1)]
        charts = []
        for dashboard in dashboards:
            for name, table in expected[dashboard["slug"]].items():
                charts.append({
                    "id": 40 + len(charts), "slice_name": name,
                    "datasource_id": ids[table], "datasource_type": "table",
                    "dashboards": [{"id": dashboard["id"]}],
                })
        catalogs = {
            "/api/v1/database/": [{"database_name": "Dashboard Data", "id": 42}],
            "/api/v1/security/roles/": [{"name": "Gamma", "id": 7}, {"name": "DashboardOperator", "id": 9}],
            "/api/v1/chart/": charts,
            "/api/v1/dashboard/": dashboards,
        }

        def request(method, path, **kwargs):
            if method == "GET":
                return {"count": len(catalogs[path]), "result": catalogs[path]}
            self.assertEqual(method, "PUT")
            self.assertNotIn("dashboards", kwargs["json"])
            return {}

        self.api.request.reset_mock()
        self.api.request.side_effect = request
        with (
            patch.dict(provision.os.environ, {"SOURCE_FORMAT": "mtp-v2"} if mtp_v2 else {}, clear=True),
            patch.object(provision, "SupersetAPI", return_value=self.api),
            patch.object(provision, "provision_datasets", return_value=ids) as datasets,
            patch.object(provision, "grant_operator_log_dataset_access"),
            patch("builtins.print") as output,
        ):
            provision.main()
        datasets.assert_called_once_with(self.api, 42, mtp_v2=mtp_v2)
        reads = [c.args[1] for c in self.api.request.call_args_list if c.args[0] == "GET"]
        self.assertCountEqual(reads, catalogs)
        self.assertIn(
            "detail=3 datasets=24 charts=17" if mtp_v2 else "detail=3 datasets=23 charts=16",
            output.call_args.args[0],
        )

    def test_role_post_preserves_existing_permissions(self):
        resources = [
            {"id": i, "permission": {"name": "datasource_access"},
             "view_menu": {"name": f"[Dashboard Data].[{table}](id:{self.ids[table]})"}}
            for i, table in enumerate(provision.OPERATOR_TABLES, 10)
        ]
        self.api.request.side_effect = [
            {"count": len(resources), "result": resources}, {"result": [{"id": 10}, {"id": 99}]}, {},
        ]
        provision.grant_operator_log_dataset_access(self.api, 7, "Dashboard Data", self.ids)
        self.api.request.assert_called_with(
            "POST", "/api/v1/security/roles/7/permissions",
            json={"permission_view_menu_ids": [10, 11, 12, 13, 99]},
        )


if __name__ == "__main__":
    unittest.main()
