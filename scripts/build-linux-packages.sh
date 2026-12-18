#!/usr/bin/env bash
set -euo pipefail
umask 022

repo="$(git rev-parse --show-toplevel)"
revision="$(git -C "$repo" rev-parse --verify "${1:-HEAD}^{commit}")"
# The pilot deliberately does not own the same RPM/DEB name and install root.
if git -C "$repo" cat-file -e "$revision:templates/mtp-v2" 2>/dev/null; then
    printf 'MTP v2 uses its own Compose bundle; do not build it as the legacy RPM/DEB.\n' >&2
    exit 1
fi
if ! package_version="$(git -C "$repo" show "$revision:packaging/version" 2>/dev/null)"; then
    printf 'Missing packaging/version in %s; build older revisions with their own script.\n' "$revision" >&2
    exit 1
fi
if [[ ! "$package_version" =~ ^([0-9]+\.[0-9]+\.[0-9]+)-([0-9]+)$ ]]; then
    printf 'Expected major.minor.patch-release in packaging/version at %s.\n' "$revision" >&2
    exit 1
fi
version="${BASH_REMATCH[1]}"
release="${BASH_REMATCH[2]}"
SOURCE_DATE_EPOCH="$(git -C "$repo" show -s --format=%ct "$revision")"
export SOURCE_DATE_EPOCH
mkdir -p "${2:-delivery}"
output="$(cd "${2:-delivery}" && pwd)"
stage="$(mktemp -d)"
trap 'rm -r -- "$stage"' EXIT

mkdir -p "$stage/payload" "$stage/rpm/SOURCES" "$stage/deb/DEBIAN"
git -C "$repo" archive "$revision" .dockerignore .env.example README.md compose.yaml docs infra ingest |
    tar -x -C "$stage/payload"
printf '%s\n' "$revision" > "$stage/payload/SOURCE-REVISION"
touch -d "@$SOURCE_DATE_EPOCH" "$stage/payload/SOURCE-REVISION"
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$SOURCE_DATE_EPOCH" \
    -C "$stage/payload" -cf "$stage/rpm/SOURCES/manager-dashboard-payload.tar" .
git -C "$repo" show "$revision:packaging/manager-dashboard-compose.spec" > "$stage/rpm/package.spec"
git -C "$repo" show "$revision:packaging/deb.control" > "$stage/deb/DEBIAN/control"
printf 'Version: %s-%s\n' "$version" "$release" >> "$stage/deb/DEBIAN/control"
mkdir -p "$stage/deb/usr/share"
cp -a "$stage/payload" "$stage/deb/usr/share/manager-dashboard"

rpm_file="manager-dashboard-compose-$version-$release.noarch.rpm"
deb_file="manager-dashboard-compose_${version}-${release}_all.deb"

podman run --rm -e SOURCE_DATE_EPOCH -v "$stage:/work:Z" registry.fedoraproject.org/fedora:45 \
    sh -ec 'dnf -qy install rpm-build
        rpmbuild -bb --define "_topdir /work/rpm" --define "_rpmformat 4" \
          --define "_buildhost reproducible" --define "source_date_epoch_from_changelog 0" \
          --define "use_source_date_epoch_as_buildtime 1" \
          --define "build_mtime_policy clamp_to_source_date_epoch" \
          --define "delivery_version $1" --define "delivery_release $2" /work/rpm/package.spec' \
    sh "$version" "$release"

podman run --rm -e SOURCE_DATE_EPOCH -v "$stage:/work:Z" docker.io/library/debian:trixie-slim \
    dpkg-deb --root-owner-group --build /work/deb "/work/$deb_file"

cp "$stage/rpm/RPMS/noarch/$rpm_file" "$stage/$deb_file" "$output/"
(cd "$output" && sha256sum "$rpm_file" "$deb_file" > SHA256SUMS)
