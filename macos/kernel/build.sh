#!/bin/sh
# Cross-build the bloodbox guest kernel natively on macOS with LLVM. Usage: build.sh [--docker] [make-target...]
# With --docker the one for the Docker profile: docker.config on top, a build tree of its own, build/Image.docker.
set -eu
top=$(cd "$(dirname "$0")/.." && pwd)
cache=$top/.cache; src=$cache/src/linux; out=$cache/build/linux; to=$top/build/Image; config=$top/kernel/bloodbox.config
llvm=${LLVM_PREFIX:-/opt/homebrew/opt/llvm}
[ -f "$src/Makefile" ] || { echo "run scripts/fetch.sh first" >&2; exit 1; }
mkdir -p "$out"
if [ "${1:-}" = --docker ]; then
  shift; out=$out-docker; to=$to.docker; mkdir -p "$out"
  # what docker.config turns off is left out of the first part
  sed -n 's/^# \(CONFIG_[A-Z0-9_]*\) is not set$/^\1=/p' "$top/kernel/docker.config" >"$out/off"
  { grep -v -f "$out/off" "$config"; cat "$top/kernel/docker.config"; } >"$out/fragment"; config=$out/fragment
fi
# local GNU make/sed first; ld.lld may live in a separate Homebrew formula
export PATH="$cache/tools/bin:$llvm/bin:/opt/homebrew/opt/lld/bin:$PATH"
export KBUILD_BUILD_USER=bloodbox KBUILD_BUILD_HOST=local KBUILD_BUILD_TIMESTAMP='2026-01-01'
mk() { make -C "$src" O="$out" ARCH=arm64 LLVM=1 LLVM_IAS=1 \
  HOSTCFLAGS="-I$top/kernel/hostinc -include $top/kernel/hostinc/compat.h -D_UUID_T -D__GETHOSTUUID_H" "$@"; }
mk KCONFIG_ALLCONFIG="$config" allnoconfig >/dev/null
# every requested =y symbol must have survived dependency resolution
grep '=y$' "$config" | while read -r l; do
  grep -qx "$l" "$out/.config" || echo "config dropped: $l" >&2; done
mk -j"$(sysctl -n hw.ncpu)" "${@:-Image}"
mkdir -p "$top/build"; cp "$out/arch/arm64/boot/Image" "$to.new"
# never rewrite in place: running VMs map this file
mv "$to.new" "$to"
ls -l "$to"
