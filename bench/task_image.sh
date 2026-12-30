#!/usr/bin/env bash
# Rootless umoci builds can leave the staging directory at mode 0700. A VM
# using that directory as a read-only root cannot traverse it after setuid.
# Repack once, normalizing the synthetic root for every runtime in this test.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
case ${1:-} in
    python|node|gcc) image=$1 ;;
    *) exit 2 ;;
esac
stage=$(mktemp -d build/.task-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
sqfs2tar -r . -s -X "build/$image.sqfs" |
    mksquashfs - "$stage/root.sqfs" -tar -noappend -no-progress -quiet \
        -comp zstd -b 32768 -processors 4 -no-xattrs \
        -root-mode 0755 -root-uid 0 -root-gid 0 -root-time 0
mv "$stage/root.sqfs" "build/task-$image.sqfs"
