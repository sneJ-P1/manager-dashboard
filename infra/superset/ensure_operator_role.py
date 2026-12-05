from superset.app import create_app


app = create_app()
with app.app_context():
    security = app.appbuilder.sm
    security.add_role("DashboardOperator")
    gamma = security.find_role("Gamma")
    # Keep configuration archives with administrators. Data queries still use dashboard access.
    for grant in list(gamma.permissions):
        if (
            grant.view_menu.name in {"Dashboard", "Chart", "Dataset"}
            and grant.permission.name in {"can_export", "can_export_as_example"}
        ):
            security.del_permission_role(gamma, grant)
