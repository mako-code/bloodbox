#!/bin/sh
# From nothing to a tested install: sources, kernel, VMM, images, snapshots.
set -eu
top=$(cd "$(dirname "$0")/.." && pwd); cd "$top"
scripts/fetch.sh
# Rebuild after a config or recipe change, even on an existing installation.
# Only publish the stamp once the complete kernel has been installed.
shasum -a 256 kernel/build.sh kernel/bloodbox.config kernel/hostinc/* scripts/sources.txt >.cache/build/Image.inputs
if [ ! -s build/Image ] || ! cmp -s .cache/build/Image.inputs build/Image.inputs; then
    kernel/build.sh >.cache/build/kernel.log 2>&1 || { tail -20 .cache/build/kernel.log >&2; exit 1; }
    mv .cache/build/Image.inputs build/Image.inputs
fi
make all
[ -f build/images/alpine.img ] || scripts/build-image.sh alpine .cache/dl/alpine-minirootfs-3.25.1-aarch64.tar.gz
[ -f build/images/ubuntu.img ] || scripts/build-image.sh ubuntu .cache/dl/ubuntu-base-26.04.1-base-arm64.tar.gz
for i in alpine ubuntu; do build/bloodbox snapshot $i; done
