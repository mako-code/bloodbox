#!/bin/bash
# Benchmark dependency only. Never register or replace a system-wide engine.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
version=1.46.2
name=smolvm-$version-linux-x86_64
mkdir -p .tools/smolvm
cd .tools/smolvm
if [[ ! -e release.tar.gz ]]; then
    curl -fsSL --retry 3 "https://github.com/smol-machines/smolvm/releases/download/v$version/$name.tar.gz" -o release.tar.gz.part
    mv release.tar.gz.part release.tar.gz
fi
echo '4e252cf0950edb6aecf8015f02f0b7b513ca631b2a490722a677cb59dd09af3d  release.tar.gz' | sha256sum -c
if [[ ! -d $name ]]; then
    tar --no-same-owner --no-same-permissions -xzf release.tar.gz
fi
cd "$name"
sha256sum --quiet -c checksums.txt
