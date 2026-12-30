#!/bin/sh
# Download pinned sources into .cache/dl, verify SHA-256, build local helper tools, unpack the kernel.
set -eu
top=$(cd "$(dirname "$0")/.." && pwd); c=$top/.cache; j=$(sysctl -n hw.ncpu)
mkdir -p "$c/dl" "$c/build" "$c/src" "$c/tools"
grep -v '^#' "$top/scripts/sources.txt" | while read -r sum file url; do
  f=$c/dl/$file
  [ -f "$f" ] || { echo "fetching $file"; curl -fsSL --proto '=https' --retry 3 -o "$f.part" "$url"; mv "$f.part" "$f"; }
  echo "$sum  $f" | shasum -a 256 -c - >/dev/null || { echo "checksum mismatch: $f" >&2; exit 1; }
done
unpack() { [ -d "$2" ] || { mkdir -p "$2.part"; tar -xf "$c/dl/$1" -C "$2.part" --strip-components 1; mv "$2.part" "$2"; }; }
tool() { # archive name
  unpack "$1" "$c/build/$2"
  [ -x "$c/tools/bin/$2" ] || (cd "$c/build/$2" && ./configure --prefix="$c/tools" --disable-nls && make -j"$j" && make install) >"$c/build/$2.log" 2>&1
}
tool make-4.4.1.tar.gz make
tool sed-4.9.tar.xz sed
unpack e2fsprogs-1.47.4.tar.xz "$c/build/e2fs"
[ -x "$c/tools/bin/mke2fs" ] || {
  (cd "$c/build/e2fs" && ./configure --prefix="$c/tools" --disable-nls --disable-fuse2fs --without-libarchive --disable-uuidd && make -j"$j") >"$c/build/e2fs.log" 2>&1
  cp "$c/build/e2fs/misc/mke2fs" "$c/build/e2fs/e2fsck/e2fsck" "$c/tools/bin/"
}
# case-colliding netfilter files overwrite each other on default APFS; netfilter is not built
unpack linux-6.18.71.tar.xz "$c/src/linux"
