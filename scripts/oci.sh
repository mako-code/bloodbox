#!/usr/bin/env bash
# Resolve a trusted Linux/amd64 image offline from the guest. Keep the unpacker
# unprivileged. The VMM consumes only the final immutable filesystem.
set -euo pipefail
. "$(dirname "$0")/compression.sh"
name=${1:?expected local name}
ref=${2:?expected registry reference}
[[ $name =~ ^[a-z][a-z0-9_-]{0,31}$ && $name != alpine && $name != ubuntu ]]
mkdir -p build .tools
stage=$(mktemp -d .tools/import-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
skopeo --override-os linux --override-arch amd64 copy --retry-times 3 \
    "docker://$ref" "oci:$stage/image:root"
umoci unpack --rootless --image "$stage/image:root" "$stage/bundle"
# Keep the image's own variables, such as PATH and toolchain locations. The
# guest reads this list once at boot. Add it to the archive directly, never
# through a path inside the untrusted tree.
skopeo inspect --config "oci:$stage/image:root" | python3 -I scripts/image-env.py >"$stage/env"
rm -f -- "$stage/bundle/rootfs/.bloodbox-env"
mksquashfs "$stage/bundle/rootfs" "$stage/root.sqfs" -noappend -no-progress \
    -all-root "${compression[@]}" -b 32768 -processors 4 -no-xattrs \
    -p ".bloodbox-env f 444 0 0 cat $stage/env"
mv "$stage/root.sqfs" "build/$name.sqfs"
