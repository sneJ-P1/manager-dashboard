#!/usr/bin/env bash
set -euo pipefail

repo="$(git rev-parse --show-toplevel)"
revision="$(git -C "$repo" rev-parse --verify "${1:-HEAD}^{commit}")"
version=0.1.2
release=1
mkdir -p "${2:-delivery}"
output="$(cd "${2:-delivery}" && pwd)"
stage="$(mktemp -d)"
trap 'rm -r -- "$stage"' EXIT

mkdir -p "$stage/payload" "$stage/rpm/SOURCES" "$stage/deb/DEBIAN"
git -C "$repo" archive "$revision" .dockerignore .env.example README.md compose.yaml docs infra ingest templates |
    tar -x -C "$stage/payload"
printf '%s\n' "$revision" > "$stage/payload/SOURCE-REVISION"
tar -C "$stage/payload" -cf "$stage/rpm/SOURCES/manager-dashboard-payload.tar" .
git -C "$repo" show "$revision:packaging/manager-dashboard-compose.spec" > "$stage/rpm/package.spec"
git -C "$repo" show "$revision:packaging/deb.control" > "$stage/deb/DEBIAN/control"
printf 'Version: %s-%s\n' "$version" "$release" >> "$stage/deb/DEBIAN/control"
mkdir -p "$stage/deb/usr/share"
cp -a "$stage/payload" "$stage/deb/usr/share/manager-dashboard"

rpm_file="manager-dashboard-compose-$version-$release.noarch.rpm"
deb_file="manager-dashboard-compose_${version}-${release}_all.deb"

podman run --rm -v "$stage:/work:Z" registry.fedoraproject.org/fedora:45 \
    sh -ec 'dnf -qy install rpm-build
        rpmbuild -bb --define "_topdir /work/rpm" --define "_rpmformat 4" \
          --define "delivery_version $1" --define "delivery_release $2" /work/rpm/package.spec' \
    sh "$version" "$release"

podman run --rm -v "$stage:/work:Z" docker.io/library/debian:trixie-slim \
    dpkg-deb --root-owner-group --build /work/deb "/work/$deb_file"

cp "$stage/rpm/RPMS/noarch/$rpm_file" "$stage/$deb_file" "$output/"
(cd "$output" && sha256sum "$rpm_file" "$deb_file" > SHA256SUMS)
