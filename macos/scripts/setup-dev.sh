#!/bin/sh
# Images with Python, Node.js and GCC for bench/developer.py. Run `make setup` first.
# Usage: setup-dev.sh [NAME...]     (default: python node gcc; about 0.7 GB of downloads and 2 GB on disk, all below .cache and build)
set -eu
top=$(cd "$(dirname "$0")/.." && pwd); cd "$top"
[ $# -gt 0 ] || set -- python node gcc
[ -x build/bloodbox ] && [ -x .cache/tools/bin/mke2fs ] || { echo "run make setup first" >&2; exit 1; }
for i; do
  python3 -I scripts/oci.py fetch "$i"
  # Rebuild when the pin or the recipe has changed.
  { grep "^$i " scripts/oci-images.txt; shasum -a 256 scripts/oci.py scripts/build-image.sh; } >".cache/build/$i.inputs"
  if [ ! -f "build/images/$i.img" ] || ! cmp -s ".cache/build/$i.inputs" "build/$i.inputs"; then
    tar=.cache/build/$i.tar; trap 'rm -f "$tar"' EXIT
    python3 -I scripts/oci.py flatten "$i" "$tar"
    scripts/build-image.sh "$i" "$tar"; rm -f "$tar"
    mv ".cache/build/$i.inputs" "build/$i.inputs"
  fi
  build/bloodbox snapshot "$i"
done
