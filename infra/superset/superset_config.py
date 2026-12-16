import os

from sqlalchemy.engine import URL


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable {name} is missing")
    return value


secret_key = required("SUPERSET_SECRET_KEY")
if len(secret_key) < 32 or secret_key == "replace-with-a-random-secret-at-least-32-characters":
    raise RuntimeError("Set a generated SUPERSET_SECRET_KEY of at least 32 characters")

SECRET_KEY = secret_key
APP_NAME = "Дашборд руководителя"
BABEL_DEFAULT_LOCALE = "ru"
LANGUAGES = {
    "ru": {"flag": "ru", "name": "Русский"},
    "en": {"flag": "us", "name": "English"},
}
FEATURE_FLAGS = {"DASHBOARD_RBAC": True}
ENABLE_PROXY_FIX = False
THEME_DEFAULT = {"token": {"colorPrimary": "#176B72"}}
THEME_DARK = None
SQLALCHEMY_DATABASE_URI = URL.create(
    drivername="postgresql+psycopg2",
    username=required("SUPERSET_DB_USER"),
    password=required("SUPERSET_DB_PASSWORD"),
    host=required("SUPERSET_DB_HOST"),
    port=int(os.environ.get("SUPERSET_DB_PORT", "5432")),
    database=required("SUPERSET_DB_NAME"),
).render_as_string(hide_password=False)

SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
SQLALCHEMY_TRACK_MODIFICATIONS = False
ROW_LIMIT = int(os.environ.get("SUPERSET_ROW_LIMIT", "10000"))
WTF_CSRF_ENABLED = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
