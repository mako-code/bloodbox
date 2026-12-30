#!/bin/bash
# Benchmark dependencies only. Keep all sources, Cargo state and binaries local.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
case "${1:-}" in
    libkrun)
        src=libkrun
        url=https://codeload.github.com/libkrun/libkrun/tar.gz/refs/tags/v2.0.0
        sha=8c9537beca68a4877122781fc7844e48449bd23007d01a1809f1fd08270da128 ;;
    zeroboot|zeroboot-compat)
        src=zeroboot
        url=https://codeload.github.com/zerobootdev/zeroboot/tar.gz/d97720e32e320d37b04e268fdfb53bbaf8a8366f
        sha=0d21fb6b8a96b446606d30d1db2d7acec81762f7b63a826fe188f1c0fdc47c40 ;;
    *) echo "usage: $0 libkrun|zeroboot|zeroboot-compat" >&2; exit 2 ;;
esac
export TMPDIR="$PWD/build/rust-tmp" CARGO_HOME="$PWD/.tools/cargo"
export CARGO_BUILD_JOBS=${CARGO_BUILD_JOBS:-8}
mkdir -p "$TMPDIR" "$CARGO_HOME"
archive=".tools/$src.tar.gz"
if [[ ! -f $archive ]]; then
    curl -fsSL --retry 3 "$url" -o "$archive.part"
    echo "$sha  $archive.part" | sha256sum -c
    mv "$archive.part" "$archive"
fi
echo "$sha  $archive" | sha256sum -c
directory=".tools/$1"
mkdir -p "$directory"
tar --no-same-owner --strip-components=1 -C "$directory" -xzf "$archive"
cd "$directory"
if [[ $1 == libkrun ]]; then
    # ffier-impl needs a compiler with stable if-let guards.
    if command -v cargo-1.97 >/dev/null; then
        export RUSTC=rustc-1.97 RUSTDOC=rustdoc-1.97
        cargo-1.97 build --locked --release -p libkrun --features blk,ffi
    else
        cargo build --locked --release -p libkrun --features blk,ffi
    fi
    ln -sf libkrun.so target/release/libkrun.so.2
else
    if [[ $1 == zeroboot-compat ]]; then
        # The Firecracker 1.12 vCPU records on this KVM host are 312 bytes
        # farther from IOAPIC than Zeroboot's reference. For this optional
        # build only, change one parse offset. Never patch the timed code.
        sed -i 's/REF_IOAPIC: usize = 0x0591;/REF_IOAPIC: usize = 0x0459;/' src/vmm/vmstate.rs
        grep -q 'REF_IOAPIC: usize = 0x0459;' src/vmm/vmstate.rs
    fi
    cargo build --locked --release
fi
