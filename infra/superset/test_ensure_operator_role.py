"""Offline role-bootstrap checks, using the same script as the image entrypoint."""

import os
from contextlib import nullcontext
from pathlib import Path
from runpy import run_path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


SCRIPT = Path(__file__).with_name("ensure_operator_role.py")


def grant(view, permission):
    return SimpleNamespace(
        view_menu=SimpleNamespace(name=view),
        permission=SimpleNamespace(name=permission),
    )


class EnsureOperatorRoleTests(unittest.TestCase):
    def setUp(self):
        self.gamma = SimpleNamespace(permissions=[])
        self.roles = {"Gamma": self.gamma}
        self.users = {}
        self.security = Mock()
        self.security.find_role.side_effect = self.roles.get
        self.security.add_role.side_effect = lambda name: self.roles.setdefault(name, object())
        self.security.find_user.side_effect = lambda username: self.users.get(username)
        self.security.add_user.side_effect = lambda **kwargs: self.users.setdefault(kwargs["username"], kwargs)
        self.security.del_permission_role.side_effect = lambda role, item: role.permissions.remove(item)

    def bootstrap(self, **env):
        superset = ModuleType("superset")
        superset.__path__ = []
        app_module = ModuleType("superset.app")
        app_module.create_app = lambda: SimpleNamespace(
            app_context=nullcontext, appbuilder=SimpleNamespace(sm=self.security)
        )
        with patch.dict("sys.modules", {"superset": superset, "superset.app": app_module}), patch.dict(
            os.environ, env, clear=True
        ):
            run_path(str(SCRIPT), run_name="__main__")

    def test_strips_only_configuration_export_grants_even_without_demo_users(self):
        exports = [
            grant(view, permission)
            for view in ("Dashboard", "Chart", "Dataset")
            for permission in ("can_export", "can_export_as_example")
        ]
        retained = [grant("Dashboard", "can_read"), grant("Other", "can_export")]
        self.gamma.permissions[:] = exports + retained

        self.bootstrap(SUPERSET_BOOTSTRAP_LOCAL_USERS="false")
        self.bootstrap(SUPERSET_BOOTSTRAP_LOCAL_USERS="false")

        self.assertEqual(self.gamma.permissions, retained)
        self.assertEqual(self.security.del_permission_role.call_args_list, [call(self.gamma, g) for g in exports])
        self.security.add_user.assert_not_called()

    def test_bootstrap_does_not_recreate_demo_operator(self):
        self.bootstrap(SUPERSET_OPERATOR_PASSWORD="fixture-password")
        self.bootstrap()  # Existing account needs no new password.

        self.security.add_user.assert_called_once()
        user = self.users["operator-demo"]
        self.assertEqual(user["role"], [self.gamma, self.roles["DashboardOperator"]])

    def test_missing_gamma_fails_before_changing_roles(self):
        self.roles.clear()

        with self.assertRaisesRegex(RuntimeError, "^superset_gamma_role_missing$"):
            self.bootstrap(SUPERSET_BOOTSTRAP_LOCAL_USERS="false")
        self.security.add_role.assert_not_called()
        self.security.del_permission_role.assert_not_called()
        self.security.add_user.assert_not_called()
