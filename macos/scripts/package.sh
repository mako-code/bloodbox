#!/bin/sh
# Source-only archive: no binaries, downloads, images or caches.
set -eu
top=$(cd "$(dirname "$0")/.." && pwd); out=${1:-$top/.cache/bloodbox-macos-src.tar.gz}
case $out in /*) ;; *) out=$PWD/$out;; esac
cd "$top/.."
COPYFILE_DISABLE=1 bsdtar --no-xattrs --no-mac-metadata --uid 0 --gid 0 --uname '' --gname '' --exclude macos/.cache --exclude macos/build \
  --exclude .DS_Store --exclude __pycache__ -cf - macos | gzip -9n >"$out"
shasum -a 256 "$out"; ls -l "$out" | awk '{print $5 " bytes"}'
