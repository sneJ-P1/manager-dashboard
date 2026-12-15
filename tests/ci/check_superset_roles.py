from superset.app import create_app


app = create_app()
with app.app_context():
    from superset.extensions import db
    from superset.models.dashboard import Dashboard

    security = app.appbuilder.sm
    manager = security.find_user(username="manager-demo")
    operator = security.find_user(username="operator-demo")
    gamma = security.find_role("Gamma")
    operator_role = security.find_role("DashboardOperator")

    assert manager is not None, "manager_demo_missing"
    assert operator is not None, "operator_demo_missing"
    assert gamma is not None, "gamma_role_missing"
    assert operator_role is not None, "dashboard_operator_role_missing"
    assert {role.name for role in manager.roles} == {"Gamma"}, "manager_role_assignment_invalid"
    assert {role.name for role in operator.roles} == {
        "Gamma",
        "DashboardOperator",
    }, "operator_role_assignment_invalid"

    log_dashboard = (
        db.session.query(Dashboard).filter_by(slug="portfolio-logs").one_or_none()
    )
    assert log_dashboard is not None, "operator_log_dashboard_missing"
    assert {role.name for role in log_dashboard.roles} == {
        "DashboardOperator"
    }, "operator_log_dashboard_access_invalid"

    blocked_exports = {
        (grant.permission.name, grant.view_menu.name)
        for grant in gamma.permissions
        if grant.permission.name in {"can_export", "can_export_as_example"}
        and grant.view_menu.name in {"Dashboard", "Chart", "Dataset"}
    }
    assert not blocked_exports, "manager_export_permissions_present"

print("Superset manager/operator role assignment and dashboard access passed.")
