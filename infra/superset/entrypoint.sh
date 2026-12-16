#!/bin/sh
set -eu

require_bootstrap_password() {
    case "$2" in
        ""|replace-with-a-random-password)
            printf '%s\n' "Set a generated password in $1 before creating the local account" >&2
            exit 1
            ;;
    esac
}

superset db upgrade

if [ "${SUPERSET_BOOTSTRAP_LOCAL_USERS:-true}" = true ] &&
    ! superset fab list-users 2>/dev/null | grep -Eq '^username:[[:space:]]*local-admin([[:space:]]|$)'; then
    require_bootstrap_password SUPERSET_LOCAL_ADMIN_PASSWORD "${SUPERSET_LOCAL_ADMIN_PASSWORD:-}"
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
    require_bootstrap_password SUPERSET_MANAGER_PASSWORD "${SUPERSET_MANAGER_PASSWORD:-}"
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
