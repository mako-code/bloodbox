#!/usr/bin/env bash
# Resolve a trusted Linux/amd64 image offline from the guest. Keep the unpacker
# unprivileged. The VMM consumes only the final immutable filesystem.
set -euo pipefail
name=${1:?expected local name}
ref=${2:?expected registry reference}
[[ $name =~ ^[a-z][a-z0-9_-]{0,31}$ && $name != alpine && $name != ubuntu ]]
mkdir -p build .tools
stage=$(mktemp -d .tools/import-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
skopeo --override-os linux --override-arch amd64 copy --retry-times 3 \
    "docker://$ref" "oci:$stage/image:root"
umoci unpack --rootless --image "$stage/image:root" "$stage/bundle"
mksquashfs "$stage/bundle/rootfs" "$stage/root.sqfs" -noappend -no-progress \
    -all-root -comp zstd -b 32768 -processors 4 -no-xattrs
mv "$stage/root.sqfs" "build/$name.sqfs"
