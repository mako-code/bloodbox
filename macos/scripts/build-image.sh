#!/bin/sh
# Turn a root filesystem archive (tar or tar.gz) into a bloodbox image.
# Usage: build-image.sh NAME ROOTFS_ARCHIVE [SIZE, default 8g (sparse)]
set -eu
[ $# -ge 2 ] || { sed -n '2,3p' "$0" >&2; exit 2; }
top=$(cd "$(dirname "$0")/.." && pwd); name=$1; archive=$2; size=${3:-8g}
case $name in *[!A-Za-z0-9._-]*|.*|'') echo "bad image name" >&2; exit 2;; esac
b=$top/build; alpine=$top/.cache/dl/alpine-minirootfs-3.25.1-aarch64.tar.gz
mkdir -p "$b/images"; img=$b/images/.$name.$$
trap 'rm -f "$img"' EXIT
# The builder userland is Alpine's verified minirootfs, repacked as an initramfs behind our /init.
[ -f "$b/builder.cpio" ] && [ "$b/builder.cpio" -nt "$b/initramfs.cpio" ] || {
  bsdtar --format newc -cf - "@$alpine" | gzip -1 >"$b/alpine.cpio.gz"
  cat "$b/initramfs.cpio" "$b/alpine.cpio.gz" >"$b/builder.cpio"; rm "$b/alpine.cpio.gz"; }
"$top/.cache/tools/bin/mke2fs" -q -F -t ext4 -b 4096 -m 0 -L "$name" -O ^metadata_csum_seed,^orphan_file \
  -E lazy_itable_init=1,lazy_journal_init=1,nodiscard -J size=16 -N 262144 "$img" "$size"
"$b/bloodbox" _build "$img" "$archive"
"$top/.cache/tools/bin/e2fsck" -fn "$img" >/dev/null
chmod 0644 "$img"; mv "$img" "$b/images/$name.img"
echo "image $name: $(du -h "$b/images/$name.img" | cut -f1) on disk"
