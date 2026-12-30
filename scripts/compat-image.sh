#!/usr/bin/env bash
# Build the minimal PID 1 initramfs for a trusted x86-64 Linux bzImage.
# The built-in Ubuntu profile uses the image and modules from the same
# signed package set. No kernel packages are installed on the host.
set -euo pipefail
umask 077
mkdir -p build/kernels
stage=$(mktemp -d build/kernels/.import-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT

if [[ $1 == --ubuntu ]]; then
    name=ubuntu
    cache=.tools/ubuntu-kernel
    mkdir -p "$cache"
    version=7.0.0-56-generic
    fetch() {
        local file=$cache/linux-$1-$version.deb
        local path=pool/main/l/$2/linux-$1-${version}_7.0.0-56.56_amd64.deb
        if [[ ! -s $file ]]; then
            curl --retry 3 -fsSL "https://archive.ubuntu.com/ubuntu/$path" -o "$stage/package" ||
                curl --retry 3 -fsSL "https://snapshot.ubuntu.com/ubuntu/20261229T000000Z/$path" -o "$stage/package"
            echo "$3  $stage/package" | sha256sum -c
            mv "$stage/package" "$file"
        fi
        echo "$3  $file" | sha256sum -c
    }
    fetch image linux-signed 8151b2f53785fdd46b228b1765ab64bc4ba43e6f5b700e83357f5844a3bbfdba
    fetch modules linux 2434e3476eb8f77d37905fd3faddf87026507e4a66aa3e04d12ddccf2e3d34ae
    dpkg-deb --fsys-tarfile "$cache/linux-image-$version.deb" |
        tar -xOf - "./boot/vmlinuz-$version" >"$stage/vmlinuz"
    dpkg-deb --fsys-tarfile "$cache/linux-modules-$version.deb" |
        tar -xOf - "./usr/lib/modules/$version/kernel/fs/overlayfs/overlay.ko.zst" |
        zstd -qd >"$stage/module00.ko"
    # A full-system boot does not use this script's agent initrd. Keep
    # the matching generation ID driver separate for the root images.
    dpkg-deb --fsys-tarfile "$cache/linux-modules-$version.deb" |
        tar -xOf - "./usr/lib/modules/$version/kernel/drivers/virt/vmgenid.ko.zst" |
        zstd -qd >"$stage/vmgenid.ko"
    printf '%s\n' "$version" >"$stage/release"
else
    name=$1
    [[ $name =~ ^[a-zA-Z0-9_-]{1,48}$ && $name != ubuntu && $# -ge 2 && $# -le 34 ]] || {
        echo 'usage: compat-image.sh NAME VMLINUZ [UNCOMPRESSED_MODULE.ko ...]' >&2
        exit 2
    }
    [[ ! -e build/kernels/$name ]] || { echo "kernel $name already exists" >&2; exit 1; }
    cp --reflink=auto -- "$2" "$stage/vmlinuz"
    if [[ -n ${BLOODBOX_BOOT_INITRD:-} ]]; then
        cp --reflink=auto -- "$BLOODBOX_BOOT_INITRD" "$stage/boot-initrd"
    fi
    shift 2
    i=0
    for module; do
        printf -v target 'module%02d.ko' "$i"
        cp --reflink=auto -- "$module" "$stage/$target"
        ((i+=1))
    done
fi
musl-gcc -idirafter /usr/include -idirafter /usr/include/x86_64-linux-gnu -DBB_COMPAT \
    -static -Os -Wall -Wextra -Werror -s -o "$stage/init" guest/init.c
(
    cd "$stage"
    shopt -s nullglob
    files=(init module*.ko)
    chmod 0755 init
    touch -d @0 "${files[@]}"
    printf '%s\n' "${files[@]}" | cpio --quiet --reproducible -o -H newc --owner 0:0 >initrd
    [[ $(stat -c %s initrd) -le 8388608 ]] || { echo 'initrd exceeds 8 MiB' >&2; exit 1; }
    rm -- "${files[@]}"
)
if [[ $name == ubuntu ]]; then
    mkdir -p "build/kernels/$name"
    for file in vmlinuz initrd vmgenid.ko release; do
        dest=build/kernels/$name/$file
        if cmp -s "$stage/$file" "$dest"; then rm -- "$stage/$file"
        else mv -- "$stage/$file" "$dest"; fi
    done
    touch "build/kernels/$name/.built"
else
    mv -T -- "$stage" "build/kernels/$name"
fi
