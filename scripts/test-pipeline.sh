#!/usr/bin/env bash
# Run only against an ephemeral database on a private loopback network.
set -euo pipefail
cd "$(dirname "$0")/.."
stage=$(mktemp -d)
cid=
cleanup() {
    if [[ -n "$cid" ]]; then podman stop -t 3 "$cid" >/dev/null 2>&1 || true; fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
# Relabel copies, not the checkout or any mounts used by the running stack.
cp -R infra/postgres/{init,migrations} "$stage/"
mkdir "$stage/app"
cp ingest/*.py ingest/source-layout.json tests/{pipeline_integration,current_report_gate_integration,mtp_pipeline_integration}.py "$stage/app/"

run_suite() {
    cid=$(podman run --pull=never --rm -d --network none \
        --tmpfs /var/lib/postgresql/data:rw,size=256m \
        -v "$stage/init:/docker-entrypoint-initdb.d:ro,Z" -v "$stage/migrations:/migrations:ro,Z" \
        -e POSTGRES_PASSWORD=test -e SUPERSET_DB_PASSWORD=test -e DASHBOARD_DB_PASSWORD=test \
        -e DASHBOARD_INGEST_PASSWORD=test -e DASHBOARD_REPORT_PASSWORD=test -e DASHBOARD_READER_PASSWORD=test \
        docker.io/library/postgres:16.16-alpine)
    # Postgres only listens on TCP once its init scripts have finished.
    for ((i=0; i<60; i++)); do
        if podman exec "$cid" pg_isready -qh 127.0.0.1 -U postgres -d dashboard_data; then break; fi
        if ! podman container exists "$cid" || ((i == 59)); then
            echo 'Temporary PostgreSQL did not initialize' >&2
            podman logs "$cid" >&2 || true
            exit 1
        fi
        sleep 1
    done
    for migration in 016-report-readiness.sql 017-mtp-v2.sql 018-report-schedules.sql 019-source-validation-gate.sql 020-object-navigation.sql; do
        podman exec "$cid" psql -v ON_ERROR_STOP=1 -U postgres -d dashboard_data -f "/migrations/$migration"
    done
    podman exec -i "$cid" psql -X -v ON_ERROR_STOP=1 -U postgres -d dashboard_data < tests/object_navigation.sql
    podman run --pull=never --rm --network "container:$cid" -e PIPELINE_TEST_DB=isolated \
        -v "$stage/app:/app:ro,Z" --workdir /app --entrypoint python \
        "${INGEST_TEST_IMAGE:-localhost/manager-dashboard_ingester:latest}" \
        -m unittest -bv "$@"
    podman stop -t 3 "$cid" >/dev/null
    cid=
}

run_suite test_sheets_source test_report_delivery test_report_schedule pipeline_integration
# Both integration suites start from pristine tables and cannot seed each other's database.
run_suite current_report_gate_integration
run_suite test_mtp_source mtp_pipeline_integration
