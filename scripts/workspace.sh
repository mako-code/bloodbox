#!/usr/bin/env bash
# Offline project import. Never bind a host path into an untrusted VM.
set -euo pipefail
. "$(dirname "$0")/compression.sh"
umask 077
usage() {
    echo "usage: bloodbox pack NAME GIT_REPOSITORY [REV] | bloodbox pack NAME --directory DIRECTORY" >&2
    exit 2
}
[[ $# == 2 || $# == 3 ]] || usage
name=$1
[[ $name =~ ^[a-zA-Z0-9_-]{1,48}$ ]] || usage
root=$(cd "$(dirname "$0")/.." && pwd -P)
out=$root/build/workspaces
mkdir -p "$out"
tmp=$(mktemp -d "$out/.pack-XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
options=(-noappend -no-progress -no-xattrs -no-exports -exit-on-error
         "${compression[@]}" -b 32768 -processors 4 -force-uid 1000 -force-gid 1000 -root-mode 0755)
if [[ $2 == --directory ]]; then
    [[ $# == 3 && -d $3 ]] || usage
    dir=$(cd -- "$3" && pwd -P)
    if [[ $dir == / || $out/ == "$dir/"* ]]; then
        echo "the input directory must not contain the output directory" >&2
        exit 2
    fi
    # Explicit opt-in. Include dotfiles and untracked files. Avoid crossing
    # filesystem boundaries, preserve symlinks, ignore no read errors.
    mksquashfs "$dir" "$tmp/files" -one-file-system-x "${options[@]}"
else
    repo=$2
    ref=${3:-HEAD}
    commit=$(git -C "$repo" rev-parse --verify --end-of-options "$ref^{commit}")
    git -C "$repo" archive --format=tar "$commit" |
        mksquashfs - "$tmp/files" -tar "${options[@]}"
    echo "Packed commit $commit"
fi
if (( $(stat -c %s "$tmp/files") > 16 * 1024 * 1024 * 1024 )); then
    echo "project image exceeds 16 GiB" >&2
    exit 1
fi
chmod 0400 "$tmp/files"
mv -T "$tmp/files" "$out/$name.sqfs"
echo "BLOODBOX_WORKSPACE=$name"

# A cached startup of a workspace which no longer exists has no further use.
for cache in "$root"/state/.boot.*.*.*.*; do
    [[ -f $cache && ! -e $out/${cache##*.}.sqfs ]] || continue
    rm -f -- "$cache"
done
