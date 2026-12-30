#!/usr/bin/env bash
# Read trusted rootfs tar archives directly. Do not extract them on the host.
set -euo pipefail
. "$(dirname "$0")/compression.sh"
name=${1:?expected image name}
[[ $name =~ ^[a-z][a-z0-9_-]{0,31}$ ]] || exit 2
mkdir -p .tools build
case $name in
    alpine)
        url=https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/alpine-minirootfs-3.25.1-x86_64.tar.gz
        sha=b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53 ;;
    ubuntu)
        url=https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.5-base-amd64.tar.gz
        sha=e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86 ;;
    *)
        archive=${2:?expected trusted local rootfs.tar.gz}
        ;;
esac
if [[ -n ${url:-} ]]; then
    archive=.tools/$name.tar.gz
    [[ -s $archive ]] || curl --retry 3 -fsSL "$url" -o "$archive"
    echo "$sha  $archive" | sha256sum -c
fi
tmp=build/$name.sqfs.tmp.$$
trap 'rm -f "$tmp"' EXIT
gzip -dc "$archive" | mksquashfs - "$tmp" -tar -noappend -no-progress "${compression[@]}" -b 32768 -processors 4 -no-xattrs
mv "$tmp" build/$name.sqfs
