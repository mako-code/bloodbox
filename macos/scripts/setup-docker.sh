#!/bin/sh
# The Docker profile: a kernel with namespaces, overlayfs and bridges, and the image `docker` with a pinned Docker engine. Run `make setup` first.
# Usage: setup-docker.sh [NAME...]     NAME: further images from scripts/oci-images.txt that the engine shall contain, next to alpine
# There is no network in the VM, so every image a container or a build starts from has to be put in here, or loaded with `docker load`.
# Downloads 112 MB, plus those images. Everything stays below .cache and build; nothing from an image runs on the host.
set -eu
top=$(cd "$(dirname "$0")/.." && pwd); cd "$top"
[ -x build/bloodbox ] && [ -x .cache/tools/bin/mke2fs ] || { echo "run make setup first" >&2; exit 1; }
shasum -a 256 kernel/build.sh kernel/*.config kernel/hostinc/* scripts/sources.txt >.cache/build/Image.docker.inputs
if [ ! -s build/Image.docker ] || ! cmp -s .cache/build/Image.docker.inputs build/Image.docker.inputs; then
  kernel/build.sh --docker >.cache/build/kernel-docker.log 2>&1 || { tail -20 .cache/build/kernel-docker.log >&2; exit 1; }
  mv .cache/build/Image.docker.inputs build/Image.docker.inputs
fi
{ grep "^docker " scripts/oci-images.txt; for i in alpine-oci "$@"; do grep "^$i " scripts/oci-images.txt || { echo "$i is not in scripts/oci-images.txt" >&2; exit 1; }; done
  shasum -a 256 scripts/oci.py scripts/build-image.sh scripts/docker-*; } >.cache/build/docker.inputs
if [ ! -f build/images/docker.img ] || ! cmp -s .cache/build/docker.inputs build/docker.inputs; then
  tar=.cache/build/docker.$$.tar; trap 'rm -f "$tar" build/images/docker-new.img' EXIT
  python3 -I scripts/oci.py fetch docker alpine-oci "$@"
  python3 -I scripts/oci.py flatten docker "$tar"
  python3 -I scripts/oci.py add "$tar" scripts/docker-engine.sh usr/local/libexec/bloodbox-engine 755
  python3 -I scripts/oci.py add "$tar" scripts/docker-daemon.json etc/docker/daemon.json 644
  scripts/build-image.sh docker-new "$tar"
  for i in alpine-oci "$@"; do
    python3 -I scripts/oci.py archive "$i" "$tar"
    build/bloodbox _prepare build/images/docker-new.img "$tar"
  done
  .cache/tools/bin/e2fsck -fn build/images/docker-new.img >/dev/null
  mv build/images/docker-new.img build/images/docker.img
  mv .cache/build/docker.inputs build/docker.inputs
fi
build/bloodbox snapshot --docker docker
