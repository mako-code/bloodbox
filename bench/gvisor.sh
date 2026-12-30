#!/usr/bin/env bash
# Install only the pinned benchmark runtime and its companion binaries here.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .tools/gvisor
cd .tools/gvisor
url=https://storage.googleapis.com/gvisor/releases/release/20261229.0/x86_64/gvisor.tar.zstd
sha=c19e6bb8ea8620e19247f09d3132063739a71b20116aa942b401eb5b8a534c29dadb71b0218b6e0df3235a3b92e6e0486978a411404ecf0f24e16d8c8b5c9c9d
if ! [[ -s gvisor.tar.zstd ]]; then
    curl -fsSL --retry 3 "$url" -o gvisor.tar.zstd.part
    mv gvisor.tar.zstd.part gvisor.tar.zstd
fi
echo "$sha  gvisor.tar.zstd" | sha512sum -c
tar --zstd -xf gvisor.tar.zstd
./runsc --version
