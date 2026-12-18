#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

workdir=""

log() {
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

fail() {
    log "ERROR: $*" >&2
    exit 1
}

: "${RESTIC_REPOSITORY:?RESTIC_REPOSITORY is required}"
: "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE is required}"
: "${BACKUP_HOSTNAME:?BACKUP_HOSTNAME is required}"

if [[ ! -r "$RESTIC_PASSWORD_FILE" ]]; then
    fail "repository password file is not readable: $RESTIC_PASSWORD_FILE"
fi

operation="${1:-run}"
cleanup() {
    status=$?
    if [[ "$operation" == run && "$status" -ne 0 ]]; then
        log "ERROR: backup run failed with exit code $status" >&2
    fi
    if [[ -n "$workdir" && -d "$workdir" ]]; then
        rm -rf -- "$workdir"
    fi
}
trap cleanup EXIT
case "$operation" in
    init)
        exec restic init
        ;;
    snapshots)
        exec restic snapshots --host "$BACKUP_HOSTNAME" --tag manager-dashboard
        ;;
    ls)
        [[ $# -eq 2 ]] || fail "usage: ls SNAPSHOT_ID"
        exec restic ls "$2"
        ;;
    dump)
        [[ $# -eq 3 ]] || fail "usage: dump SNAPSHOT_ID PATH"
        exec restic dump "$2" "$3"
        ;;
    check)
        exec restic check
        ;;
    run)
        : "${PGHOST:?PGHOST is required}"
        : "${DASHBOARD_DB_USER:?DASHBOARD_DB_USER is required}"
        : "${DASHBOARD_DB_PASSWORD:?DASHBOARD_DB_PASSWORD is required}"
        : "${SUPERSET_DB_USER:?SUPERSET_DB_USER is required}"
        : "${SUPERSET_DB_PASSWORD:?SUPERSET_DB_PASSWORD is required}"

        if ! restic cat config >/dev/null 2>&1; then
            fail "repository is not initialized; run the one-time 'init' operation first"
        fi

        run_id="$(cat /proc/sys/kernel/random/uuid)"
        created_at="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        backup_dir=/tmp/manager-dashboard-backup
        if ! mkdir -m 0700 -- "$backup_dir"; then
            if [[ -e "$backup_dir" || -L "$backup_dir" ]]; then
                fail "temporary backup directory already exists"
            fi
            fail "failed to create the temporary backup directory"
        fi
        # The EXIT trap removes only a directory created by this invocation.
        workdir="$backup_dir"
        log "Starting backup set $run_id"

        log "Backing up dashboard_data"
        PGPASSWORD="$DASHBOARD_DB_PASSWORD" pg_dump \
            --no-password --format=custom --compress=0 \
            --host "$PGHOST" --port "${PGPORT:-5432}" \
            --username "$DASHBOARD_DB_USER" --dbname dashboard_data \
            --file "$workdir/dashboard_data.dump"

        log "Backing up superset_meta"
        PGPASSWORD="$SUPERSET_DB_PASSWORD" pg_dump \
            --no-password --format=custom --compress=0 \
            --host "$PGHOST" --port "${PGPORT:-5432}" \
            --username "$SUPERSET_DB_USER" --dbname superset_meta \
            --file "$workdir/superset_meta.dump"

        cat > "$workdir/manifest.txt" <<EOF
backup_set_id=$run_id
created_at_utc=$created_at
postgres_client=$(pg_dump --version)
restic=$(restic version | head -n 1)
databases=dashboard_data,superset_meta
EOF

        log "Writing one encrypted snapshot for both databases and manifest"
        restic backup --host "$BACKUP_HOSTNAME" --tag manager-dashboard "$workdir"

        log "Applying retention: 12 weekly, 12 monthly, 5 yearly snapshots"
        restic forget --group-by host,tags --host "$BACKUP_HOSTNAME" --tag manager-dashboard \
            --keep-weekly 12 --keep-monthly 12 --keep-yearly 5 --prune
        log "Backup set $run_id completed successfully"
        ;;
    *)
        fail "unsupported operation '$operation'; use init, run, snapshots, ls, dump, or check"
        ;;
esac
