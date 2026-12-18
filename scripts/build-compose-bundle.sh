#!/usr/bin/env bash
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel)"
revision="${1:-HEAD}"
output_directory="${2:-$(dirname "$repo_root")/delivery}"
commit="$(git -C "$repo_root" rev-parse --short=12 "$revision")"
archive="$output_directory/manager-dashboard-compose-$commit.tar.gz"

mkdir -p "$output_directory"
paths=(.dockerignore .gitignore .env.example README.md compose.yaml docs infra ingest)
if git -C "$repo_root" cat-file -e "$revision:templates/mtp-v2" 2>/dev/null; then
    paths+=(templates/mtp-v2)
fi
git -C "$repo_root" archive \
    --format=tar.gz \
    --prefix=manager-dashboard/ \
    "$revision" \
    "${paths[@]}" \
    > "$archive"
(cd "$output_directory" && sha256sum "${archive##*/}" > "${archive##*/}.sha256")

printf 'Bundle: %s\n' "$archive"
printf 'SHA-256: %s\n' "$(sha256sum "$archive" | cut -d ' ' -f 1)"
