#!/usr/bin/env python3
"""Add checked-hash bytecode to a separate copy of the pinned Python image.

Compile inside the guest, using its own Python, at the original absolute paths.
Stream the source into the new filesystem. No guest program or bytecode runs on
the host. Only the host chooses archive names, using the original file list.
"""
import argparse
import io
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box

BUILD = ROOT / "build"
STDLIB = "usr/local/lib/python3.13/"
TAG = "cpython-313"
HEADER = struct.Struct("<II")

COMPILER = r"""
import sys

if sys.implementation.cache_tag != "cpython-313":
    raise ValueError(sys.implementation.cache_tag)
if sys.argv[1] == "startup":
    import json, traceback
    try:
        raise RuntimeError("traceback")
    except RuntimeError:
        traceback.format_exc()
    selected = {getattr(m, "__file__", None) for m in tuple(sys.modules.values())}
else:
    selected = None

import py_compile, struct
from pathlib import Path
paths = Path("sources").read_text().splitlines()
with open("cache", "xb") as out:
    for index, src in enumerate(paths):
        if selected is not None and src not in selected:
            continue
        py_compile.compile(src, cfile="cached.pyc", dfile=src, doraise=True, optimize=0,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        data = Path("cached.pyc").read_bytes()
        out.write(struct.pack("<II", index, len(data)))
        out.write(data)
"""


def caches(file, sources):
    last = -1
    while head := file.read(HEADER.size):
        index, size = HEADER.unpack(head)
        if not (last < index < len(sources) and 16 < size <= 4 << 20):
            raise ValueError("invalid guest bytecode header")
        last = index
        data = file.read(size)
        if len(data) != size or data[4:8] != b"\3\0\0\0":
            raise ValueError("expected complete checked-hash bytecode")
        src = sources[index]
        yield src.parent / "__pycache__" / f"{src.stem}.{TAG}.pyc", data


def bundle(src, out, scope):
    files, sources = set(), []
    for entry in src:
        path = PurePosixPath(entry.name)
        if path.is_absolute() or ".." in path.parts or "\n" in entry.name:
            raise ValueError("unexpected path in source image")
        if not path.parts:
            continue
        files.add(path)
        if (entry.isfile() and str(path).startswith(STDLIB) and path.suffix == ".py"
                and "site-packages" not in path.parts):
            sources.append(path)
        out.addfile(entry, src.extractfile(entry) if entry.isfile() else None)
    if not sources or len(sources) > 4096:
        raise ValueError("expected the pinned Python standard library")
    count = 0
    size = 0
    with Box("python", memory=384) as vm:
        vm.put("sources", "".join(f"/{path}\n" for path in sources).encode())
        vm.checked("exec", argv=["python3", "-B", "-c", COMPILER, scope],
                   env={"PYTHONHASHSEED": "0"}, timeout_ms=120000)
        with vm.open_artifact("cache", max_bytes=48 << 20) as cache:
            for path, data in caches(cache, sources):
                if path in files:
                    raise ValueError(f"source image already contains {path}")
                if path.parent not in files:
                    folder = tarfile.TarInfo(f"./{path.parent}")
                    folder.type = tarfile.DIRTYPE
                    folder.mode = 0o755
                    out.addfile(folder)
                    files.add(path.parent)
                info = tarfile.TarInfo(f"./{path}")
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
                files.add(path)
                count += 1
                size += len(data)
    if not count or (scope == "all" and count != len(sources)):
        raise ValueError("missing bytecode")
    return count, size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("startup", "all"), default="startup")
    parser.add_argument("--name", default="python-ready")
    args = parser.parse_args()
    if not re.fullmatch("python-ready(?:-[a-z0-9_-]{1,30})?", args.name):
        parser.error("use python-ready or a python-ready- suffix")
    original = BUILD / "python.sqfs"
    if not original.is_file() or original.is_symlink():
        parser.error("expected a local build/python.sqfs")
    with tempfile.TemporaryDirectory(dir=BUILD) as temp:
        path = Path(temp) / (args.name + ".sqfs")
        with (subprocess.Popen(["sqfs2tar", "-r", ".", "-s", "-X", original],
                               stdout=subprocess.PIPE) as reader,
              subprocess.Popen(["mksquashfs", "-", path, "-tar", "-noappend", "-no-progress",
                                "-comp", "lz4", "-Xhc", "-b", "32768", "-processors", "4", "-no-xattrs",
                                "-mkfs-time", "0", "-root-time", "0", "-root-mode", "0700",
                                "-root-uid", "0", "-root-gid", "0"], stdin=subprocess.PIPE) as writer):
            with (reader.stdout, writer.stdin,
                  tarfile.open(fileobj=reader.stdout, mode="r|") as src,
                  tarfile.open(fileobj=writer.stdin, mode="w|") as out):
                count, size = bundle(src, out, args.scope)
            if reader.wait() or writer.wait():
                raise RuntimeError("Python image conversion failed")
        path.replace(BUILD / path.name)
    print(f"{args.name}: {count} caches, {size} bytes of checked-hash bytecode")


if __name__ == "__main__":
    main()
