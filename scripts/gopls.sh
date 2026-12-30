#!/usr/bin/env bash
# Release fixture for the Alpine Go guest. Never execute it on the controller.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p .tools build
name=gopls-0.21.1-r5.apk
tmp=$(mktemp -d build/gopls-XXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
pkg=".tools/$name"
sha=ebbb1f9fbf440c18be7fce81cddb3ff8c898b5347b97ce849f65d1db2176aca2
if [[ ! -s $pkg ]]; then
    curl -fsSL --retry 3 "https://dl-cdn.alpinelinux.org/alpine/v3.25/community/x86_64/$name" -o "$tmp/gopls.apk"
    echo "$sha  $tmp/gopls.apk" | sha256sum -c
    mv "$tmp/gopls.apk" "$pkg"
fi
echo "$sha  $pkg" | sha256sum -c
tar --warning=no-unknown-keyword -izxOf "$pkg" usr/bin/gopls >"$tmp/gopls"
test -s "$tmp/gopls"
mv "$tmp/gopls" build/guest-gopls
