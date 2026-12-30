#!/usr/bin/env bash
# Build the optional guest Docker appliance or the pinned OS exercise image.
# No host daemon, privileged unpack, Docker socket or installation scripts.
set -euo pipefail
. "$(dirname "$0")/compression.sh"
cd "$(dirname "$0")/.."
case ${1:-} in
  docker)
    repo=docker
    sha=2e5afaf0dca61bfd7da2939d4d446772b9fdcd2f9da0d18a4613d4a454dfb30c ;;
  stress)
    repo=ubuntu
    sha=a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd ;;
  *) echo "usage: scripts/workload-image.sh docker|stress" >&2; exit 2 ;;
esac
cache=$PWD/.tools/workloads
mkdir -p "$cache" build
stage=$(mktemp -d "$cache/.build-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
img=$cache/$repo-$sha
if [[ ! -f $img/index.json ]]; then
    skopeo --override-os linux --override-arch amd64 copy --retry-times 3 \
        "docker://docker.io/library/$repo@sha256:$sha" "oci:$stage/image:root"
    mv "$stage/image" "$img"
fi
umoci unpack --rootless --image "$img:root" "$stage/bundle"
tree=$stage/bundle/rootfs
case $1 in
  docker)
    # One verified offline rootfs per distro for docker import.
    echo 'b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53  .tools/alpine.tar.gz
e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86  .tools/ubuntu.tar.gz' | sha256sum -c
    mkdir -p "$tree/opt/images" "$tree/etc/docker"
    chmod 0755 "$tree/opt/images" "$tree/etc/docker"
    cp --reflink=auto .tools/{alpine,ubuntu}.tar.gz "$tree/opt/images/"
    chmod 0444 "$tree/opt/images/"*
    grep -q '^docker:x:2375:' "$tree/etc/group"
    # The classic image store and overlay2 share the VM's bounded tmpfs.
    printf '%s\n' '{"features":{"containerd-snapshotter":false},"storage-driver":"overlay2","exec-opts":["native.cgroupdriver=cgroupfs"],"bridge":"none","iptables":false,"ip6tables":false,"ip-forward":false,"ip-masq":false,"userland-proxy":false}' >"$tree/etc/docker/daemon.json"
    ;;
  stress)
    deb=$cache/apt/archives
    mkdir -p "$deb"
    while read -r hash path; do
        pkg=$deb/${path##*/}
        if [[ ! -f "$pkg" ]]; then
            curl -fsSL --retry 2 "https://archive.ubuntu.com/ubuntu/$path" -o "$stage/pkg" ||
            curl -fsSL --retry 2 "https://snapshot.ubuntu.com/ubuntu/20261229T000000Z/$path" -o "$stage/pkg"
            echo "$hash  $stage/pkg" | sha256sum -c --quiet
            mv "$stage/pkg" "$pkg"
        fi
        echo "$hash  $pkg" | sha256sum -c --quiet
        dpkg-deb --extract "$pkg" "$tree"
    done <scripts/ubuntu-stress.lock
    ;;
esac
mksquashfs "$tree" "$stage/files" -noappend -no-progress -no-xattrs -all-root \
    "${compression[@]}" -b 32768 -processors 4 -exit-on-error
mv "$stage/files" "build/$1.sqfs"
