import os

from superset.app import create_app


app = create_app()
with app.app_context():
    security = app.appbuilder.sm
    security.add_role("DashboardOperator")
    operator_role = security.find_role("DashboardOperator")
    if operator_role is None:
        raise RuntimeError("superset_operator_role_missing")
    gamma = security.find_role("Gamma")
    # Keep configuration archives with administrators. Data queries still use dashboard access.
    for grant in list(gamma.permissions):
        if (
            grant.view_menu.name in {"Dashboard", "Chart", "Dataset"}
            and grant.permission.name in {"can_export", "can_export_as_example"}
        ):
            security.del_permission_role(gamma, grant)

    if os.environ.get("SUPERSET_BOOTSTRAP_LOCAL_USERS", "true").lower() == "true":
        username = "operator-demo"
        if security.find_user(username=username) is None:
            password = os.environ.get("SUPERSET_OPERATOR_PASSWORD", "")
            if password in {"", "replace-with-a-random-password"}:
                raise RuntimeError(
                    "Set a generated SUPERSET_OPERATOR_PASSWORD before creating operator-demo"
                )
            gamma = security.find_role("Gamma")
            if gamma is None:
                raise RuntimeError("superset_gamma_role_missing")
            user = security.add_user(
                username=username,
                first_name="Демо",
                last_name="Оператор",
                email="operator-demo@localhost",
                role=[gamma, operator_role],
                password=password,
            )
            if user is None:
                raise RuntimeError("superset_operator_demo_creation_failed")
