#!/usr/bin/env bash
set -euo pipefail
opts=()
case ${1:-} in
    '') target=initrd ;;
    --containers) target=initrd-containers; opts+=(-DBB_ENGINE) ;;
    *) exit 2 ;;
esac
stage=$(mktemp -d build/.initrd-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
musl-gcc -idirafter /usr/include -idirafter /usr/include/x86_64-linux-gnu -static -Os \
    -Wall -Wextra -Werror -s "${opts[@]}" -o "$stage/init" guest/init.c
chmod 0755 "$stage/init"
touch -d @0 "$stage/init"
(cd "$stage" && printf 'init\n' | cpio --quiet --reproducible -o -H newc --owner 0:0) >"$stage/image"
mv "$stage/image" "build/$target"
