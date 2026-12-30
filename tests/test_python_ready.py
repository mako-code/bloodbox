"""Prepared CPython keeps source, checked hashes and rollback semantics."""
import hashlib
import os
from pathlib import PurePosixPath
import subprocess
import tarfile
import unittest

from bloodbox import Box, ROOT


BUILD = ROOT / "build"


def manifest(image):
    entries = {}
    with subprocess.Popen(["sqfs2tar", "-r", ".", "-s", "-X", BUILD / image],
                          stdout=subprocess.PIPE) as proc:
        with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            for entry in archive:
                digest = None
                if entry.isfile():
                    digest = hashlib.sha256(archive.extractfile(entry).read()).hexdigest()
                entries[entry.name] = (entry.type, entry.mode, entry.uid, entry.gid,
                                       entry.mtime, entry.linkname, digest)
        if proc.wait():
            raise RuntimeError(f"could not read {image}")
    return entries


VALIDATE = r"""
import importlib.util as util
import json, os, sys
from pathlib import Path
assert os.geteuid() == 1000
sources = []
for p in Path(sys._stdlib_dir).rglob("*.pyc"):
    source = Path(util.source_from_cache(str(p)))
    header = p.read_bytes()[:16]
    assert header[:4] == util.MAGIC_NUMBER
    assert int.from_bytes(header[4:8], "little") == 3
    assert header[8:] == util.source_hash(source.read_bytes())
    sources.append(source)
src = Path(json.__file__)
assert src in sources
missing = [p for p in Path(sys._stdlib_dir).rglob("*.py") if "site-packages" not in p.parts and p not in sources]
assert not missing, missing[:5]
# Test an edit with both length and timestamp preserved. A timestamp-only
# cache would still try to execute the old package initialization here.
copy = Path("replica.py")
copy.write_bytes(b"value = 42\n".ljust(src.stat().st_size))
os.utime(copy, ns=(src.stat().st_atime_ns, src.stat().st_mtime_ns))
cache = Path(util.cache_from_source(str(copy)))
cache.parent.mkdir(exist_ok=True)
cache.write_bytes(Path(json.__cached__).read_bytes())
import replica
assert replica.value == 42
print("checked")
"""


@unittest.skipUnless((BUILD / "python-plain.sqfs").is_file(), "make dev-images")
class PreparedPython(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE") == "1", "make verify")
    def test_source_preserved(self):
        source = manifest("python-plain.sqfs")
        ready = manifest("python.sqfs")
        for name, metadata in source.items():
            self.assertEqual(ready.pop(name), metadata, name)
        self.assertTrue(ready)
        for name, metadata in ready.items():
            self.assertIn("__pycache__", PurePosixPath(name).parts)
            self.assertIn(metadata[0], (tarfile.DIRTYPE, tarfile.REGTYPE))
            self.assertEqual(metadata[2:4], (0, 0))

    def test_checked_hash_and_branches(self):
        images = ["python"]
        if (BUILD / "python-ready-dax.erofs").is_file() and (BUILD / "vmlinux-direct").is_file():
            images.append("python-ready-dax")
        for image in images:
            with self.subTest(image=image), Box(image, memory=192) as vm:
                r = vm.exec(["python3", "-B", "-c", VALIDATE])
                self.assertEqual((r["code"], r["stdout"], r["stderr"]), (0, "checked\n", ""), r)
                self.assertTrue(vm.python("import json; d={'n': 11}")["ok"])
                with vm.fork() as child:
                    self.assertEqual(child.python("d['n'] *= 3; print(d['n'])")["stdout"], "33\n")
                    bad = child.python("raise ValueError('child')")
                    self.assertIn("ValueError: child", bad["stderr"])
                    self.assertNotIn("in evaluate", bad["stderr"])
                self.assertEqual(vm.python("print(json.dumps(d))")["stdout"], '{"n": 11}\n')
