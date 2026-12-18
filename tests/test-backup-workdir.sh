#!/usr/bin/env bash
# Test backup.sh without talking to Restic, PostgreSQL, or a real repository.
set -euo pipefail
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
repo="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
mkdir "$stage/bin"
cat > "$stage/bin/restic" <<'MOCK'
#!/usr/bin/env bash
[[ "$*" == "cat config" ]]
MOCK
printf '%s\n' '#!/usr/bin/env bash' 'exit 46' > "$stage/bin/pg_dump"
chmod +x "$stage/bin/"*
export PATH="$stage/bin:$PATH"
export RESTIC_REPOSITORY="$stage/repository"
export RESTIC_PASSWORD_FILE="$stage/password"
export BACKUP_HOSTNAME=test PGHOST=unused
export DASHBOARD_DB_USER=test DASHBOARD_DB_PASSWORD=test
export SUPERSET_DB_USER=test SUPERSET_DB_PASSWORD=test
printf 'test-only\n' > "$RESTIC_PASSWORD_FILE"

# Redirect only the documented archive path, keeping all control flow intact.
backup_dir="$stage/staging"
sed "s#/tmp/manager-dashboard-backup#$backup_dir#g" "$repo/infra/backup/backup.sh" > "$stage/backup.sh"
mkdir "$backup_dir"
printf 'belongs to a different job\n' > "$backup_dir/sentinel"

if bash "$stage/backup.sh" run > "$stage/collision.log" 2>&1; then
    echo "Expected collision to fail" >&2
    exit 1
fi
grep -q 'temporary backup directory already exists' "$stage/collision.log"
test "$(cat "$backup_dir/sentinel")" = 'belongs to a different job'
rm -- "$backup_dir/sentinel"
rmdir "$backup_dir"

code=0
bash "$stage/backup.sh" run > "$stage/failed-dump.log" 2>&1 || code=$?
# A failing dump cleans only its own staging directory.
test "$code" -eq 46
test ! -e "$backup_dir"
echo "Backup staging ownership checks passed"
