#!/usr/bin/env bash
# Extra guest build tools for the pinned GCC image. The lock comes from
# the signed Debian 13 main/amd64 Packages index. Never install on the host.
set -euo pipefail
cd "$(dirname "$0")/.."
cache=.tools/kernel-debs
mkdir -p "$cache"
stage=$(mktemp -d "$cache/.fetch-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
while read -r hash path; do
    pkg=$cache/${path##*/}
    if [[ ! -s $pkg ]]; then
        curl -fsSL --retry 2 "https://deb.debian.org/debian/$path" -o "$stage/pkg" ||
            curl -fsSL --retry 2 "https://snapshot.debian.org/archive/debian/20261229T000000Z/$path" -o "$stage/pkg"
        echo "$hash  $stage/pkg" | sha256sum --check --quiet
        mv "$stage/pkg" "$pkg"
    fi
    echo "$hash  $pkg" | sha256sum --check --quiet
done <scripts/debian-builder.lock
