#!/usr/bin/env python3
"""Build a small offline TypeScript and LSP image without a host package install."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / ".tools"
BUILD = ROOT / "build"
VERSION = "7.1.2"
BASE = "https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/alpine-minirootfs-3.25.1-x86_64.tar.gz"
ALPINE_SHA256 = "b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53"
NAME = f"typescript-linux-x64-{VERSION}.tgz"
TSC = f"https://registry.npmjs.org/@typescript/typescript-linux-x64/-/{NAME}"
TSC_SHA256 = "aebf2043dea481bfe914e5c5243c3cd988ab3b390a412340de0f96583938e866"


def asset(name, url, checksum):
    dest = TOOLS / name
    if not dest.is_file():
        with tempfile.TemporaryDirectory(dir=TOOLS) as temp:
            path = Path(temp)/name
            with urllib.request.urlopen(url,timeout=60) as src, path.open("xb") as out:
                shutil.copyfileobj(src, out)
            if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
                raise ValueError(f"{name} checksum mismatch")
            path.replace(dest)
    if hashlib.sha256(dest.read_bytes()).hexdigest() != checksum:
        raise ValueError(f"{name} checksum mismatch")
    return dest


def bundle(archive, compiler, stream):
    with tarfile.open(mode="w|", fileobj=stream) as out:
        with tarfile.open(archive, "r:gz") as src:
            for entry in src:
                out.addfile(entry, src.extractfile(entry) if entry.isfile() else None)
        with tarfile.open(compiler, "r:gz") as src:
            for entry in src:
                if not entry.name.startswith("package/") or ".." in entry.name.split("/") or not entry.isfile():
                    raise ValueError("unexpected npm tar member")
                # Keep the compiler next to its standard library and licenses.
                data = src.extractfile(entry)
                entry.name = "usr/lib/typescript/" + entry.name.removeprefix("package/")
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = "root"
                out.addfile(entry, data)
        link = tarfile.TarInfo("usr/bin/tsc")
        link.type = tarfile.SYMTYPE
        link.mode = 0o777
        link.linkname = "../lib/typescript/lib/tsc"
        out.addfile(link)


def main():
    TOOLS.mkdir(exist_ok=True)
    BUILD.mkdir(exist_ok=True)
    alpine = asset("alpine.tar.gz", BASE, ALPINE_SHA256)
    tsc = asset(NAME, TSC, TSC_SHA256)
    with tempfile.TemporaryDirectory(dir=BUILD) as temp:
        path = Path(temp) / "typescript.sqfs"
        with subprocess.Popen(["mksquashfs", "-", path, "-tar", "-noappend", "-no-progress",
                               "-comp", "lz4", "-Xhc", "-b", "32768", "-processors", "4", "-no-xattrs",
                               "-mkfs-time", "0"], stdin=subprocess.PIPE) as proc:
            with proc.stdin:
                bundle(alpine, tsc, proc.stdin)
            if proc.wait():
                raise RuntimeError("mksquashfs failed")
        path.replace(BUILD / path.name)


if __name__ == "__main__":
    main()
