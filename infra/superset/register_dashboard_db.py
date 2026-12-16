import os

from sqlalchemy.engine import URL
from superset.app import create_app


app = create_app()

with app.app_context():
    from superset import db
    from superset.models.core import Database

    uri = URL.create(
        drivername="postgresql+psycopg2",
        username=os.environ["DASHBOARD_DB_USER"],
        password=os.environ["DASHBOARD_DB_PASSWORD"],
        host=os.environ.get("DASHBOARD_DB_HOST", "postgres"),
        port=int(os.environ.get("DASHBOARD_DB_PORT", "5432")),
        database=os.environ.get("DASHBOARD_DB_NAME", "dashboard_data"),
    ).render_as_string(hide_password=False)

    connection = (
        db.session.query(Database)
        .filter_by(database_name="Dashboard Data")
        .one_or_none()
    )
    if connection is None:
        connection = Database(database_name="Dashboard Data")
    connection.sqlalchemy_uri = uri
    connection.allow_ctas = False
    connection.allow_cvas = False
    connection.allow_dml = False
    connection.expose_in_sqllab = False
    db.session.add(connection)
    db.session.commit()
