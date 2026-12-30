#!/usr/bin/env bash
# Convert a trusted installed image as a stream. Never unpack or mount it on the host.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
name=${1:?expected source image name}
[[ $# = 1 && $name =~ ^[A-Za-z0-9_-]{1,44}$ ]] || exit 2
src=build/$name.sqfs
dst=build/$name-dax.erofs
[[ -f $src && ! -L $src ]] || { echo "missing image $src" >&2; exit 1; }
[[ ! -e build/$name-dax.sqfs ]] || { echo "name $name-dax already in use" >&2; exit 1; }
stage=$(mktemp -d build/.direct-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
# DAX requires page-aligned extents without inline tails. Device memory on
# x86-64 is registered at 2 MiB granularity (512 blocks). Preserve mtimes.
sqfs2tar -r . -s -X "$src" | mkfs.erofs --quiet -E^inline_data -x-1 -b4096 \
    -T0 --mkfs-time -U00000000-0000-0000-0000-000000000000 \
    --fsalignblks=512 --tar=f "$stage/image"
size=$(stat -c %s "$stage/image")
(( size > 0 && size <= 16*1024*1024*1024 && size % 2097152 == 0 )) ||
    { echo "direct root must be 2 MiB aligned and at most 16 GiB" >&2; exit 1; }
fsck.erofs "$stage/image"
if [[ ! -f $dst || -L $dst ]] || ! cmp -s "$stage/image" "$dst"; then
    mv -T "$stage/image" "$dst"
fi
printf '%s\n' "$name-dax"
