#!/bin/sh
set -eu

superset db upgrade

if [ "${SUPERSET_BOOTSTRAP_LOCAL_USERS:-true}" = true ] &&
    ! superset fab list-users 2>/dev/null | grep -Eq '^username:[[:space:]]*local-admin([[:space:]]|$)'; then
    : "${SUPERSET_LOCAL_ADMIN_PASSWORD:?Set a local administrator password}"
    superset fab create-admin \
        --username local-admin \
        --firstname Local \
        --lastname Admin \
        --email local-admin@localhost \
        --password "$SUPERSET_LOCAL_ADMIN_PASSWORD"
fi

superset init

if [ "${SUPERSET_BOOTSTRAP_LOCAL_USERS:-true}" = true ] &&
    ! superset fab list-users 2>/dev/null | grep -Eq '^username:[[:space:]]*manager-demo([[:space:]]|$)'; then
    : "${SUPERSET_MANAGER_PASSWORD:?Set a local manager password}"
    superset fab create-user \
        --username manager-demo \
        --firstname Пилотный \
        --lastname Руководитель \
        --email manager-demo@localhost \
        --role Gamma \
        --password "$SUPERSET_MANAGER_PASSWORD"
fi

python /app/pythonpath/ensure_operator_role.py
python /app/pythonpath/register_dashboard_db.py
exec "$@"
