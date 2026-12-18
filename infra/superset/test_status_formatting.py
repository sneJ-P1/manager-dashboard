"""Verify the provisioned Superset 6.1 status rules, not just the palette."""
import json
import unittest
from unittest.mock import Mock

import provision_dashboard as provision


class StatusFormattingTests(unittest.TestCase):
    def setUp(self):
        datasets = {table: i for i, table in enumerate(provision.DATASET_COLUMNS, 100)}
        api = Mock()
        api.request.side_effect = ({"id": i} for i in range(1, 100))
        groups = provision.provision_charts(api, [], datasets)
        payloads = {i: call.kwargs["json"] for i, call in enumerate(api.request.call_args_list, 1)}
        self.formats = {
            table: json.loads(payloads[chart]["params"])["conditional_formatting"]
            for group in groups.values() for table, chart in group.items()
        }

    def test_same_object_status_through_overview_history_and_detail(self):
        names = [
            "v_manager_attention_current", "v_manager_object_current",
            "v_manager_object_by_week", "v_manager_object_detail_by_week",
        ]
        for name in names:
            self.assertEqual(self.formats[name], self.formats[names[0]])
        rules = self.formats[names[0]]
        self.assertIn({
            "column": "Статус", "operator": "=", "targetValue": "Требует внимания",
            "colorScheme": "#F9DDE3", "objectFormatting": "BACKGROUND_COLOR", "useGradient": False,
        }, rules)
        self.assertNotEqual(
            next(r["colorScheme"] for r in rules if r["targetValue"] == "Не требует внимания"),
            next(r["colorScheme"] for r in rules if r["targetValue"] == "Требует внимания"),
        )
        self.assertFalse(any("value" in r or r.get("toAllRow") for r in rules))

    def test_explicit_ingest_freshness_and_delivery_states_only(self):
        self.assertEqual(
            {(r["operator"], r["targetValue"]) for r in self.formats["v_source_health"]},
            {("is true", ""), ("is false", "")},
        )
        self.assertEqual({r["column"] for r in self.formats["v_manager_ingest_log"]}, {"Результат"})
        self.assertEqual({r["column"] for r in self.formats["v_report_readiness"]}, {"Состояние"})
        report = {r["targetValue"]: r["colorScheme"] for r in self.formats["v_report_operation_log"]}
        self.assertNotEqual(report["delivery_unknown"], report["failed"])
        self.assertNotEqual(report["delivery_unknown"], report["accepted_by_relay"])
        self.assertNotEqual(report["simulated"], report["accepted_by_relay"])
        self.assertEqual(self.formats["v_manager_mail_detail_by_week"], [])
        self.assertEqual(self.formats["v_manager_object_changes_by_week"], [])
