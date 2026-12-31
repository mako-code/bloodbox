#!/bin/bash
# Benchmark dependency only. Never register or replace a system-wide engine.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
version=1.47.1
name=smolvm-$version-linux-x86_64
mkdir -p .tools/smolvm
cd .tools/smolvm
if [[ ! -e $name.tar.gz ]]; then
    curl -fsSL --retry 3 "https://github.com/smol-machines/smolvm/releases/download/v$version/$name.tar.gz" -o $name.tar.gz.part
    mv $name.tar.gz.part $name.tar.gz
fi
echo "cfdf2bfdbba01833e0006e3292c9f552a32d26b59645a27201b751adcd8eb2eb  $name.tar.gz" | sha256sum -c
if [[ ! -d $name ]]; then
    tar --no-same-owner --no-same-permissions -xzf $name.tar.gz
fi
cd "$name"
sha256sum --quiet -c checksums.txt
