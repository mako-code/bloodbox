"""Cold disk exchange, explicit NoCloud seeds and optional independent format checks."""
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from bloodbox import ROOT, Volume
from sdk import qcow2
from sdk.nocloud import LIMIT


def name():
    return "q" + uuid.uuid4().hex


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


def run(*args):
    return subprocess.check_output(args, stderr=subprocess.PIPE)


class DiskExchange(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT/"build")))

    def private(self, disk):
        def remove():
            if disk in Volume.list():
                disk.delete()
        self.addCleanup(remove)
        return disk

    def raw(self, mib, populated=True):
        src = self.home/name()
        size = mib << 20
        with src.open("xb") as f:
            f.truncate(size)
            if populated:
                for pos in (0, 511, 4095, 8194, 65531, 1 << 20, (512 << 20)-3,
                            1025 << 20, size-8193, size-257):
                    if pos + 257 <= size:
                        os.pwrite(f.fileno(), bytes(range(256)) + b"!", pos)
                os.pwrite(f.fileno(), b"A"*(257 << 10), 4 << 20)
        return src

    def pack(self, src):
        vol = self.private(Volume.import_raw(name(), src))
        return vol.export_qcow2(self.home/name())

    def unpack(self, path):
        vol = self.private(Volume.import_qcow2(name(), path))
        return vol.export_raw(self.home/name())

    def test_roundtrip(self):
        for size, data in ((32, False), (33, True), (65, True)):
            with self.subTest(size=size):
                src = self.raw(size, data)
                image = self.pack(src)
                self.assertEqual(image.stat().st_mode & 0o077, 0)
                with image.open("rb") as f:
                    self.assertEqual(f.read(8), b"QFI\xfb\0\0\0\3")
                self.assertEqual(sha(src), sha(self.unpack(image)))
                with patch("sdk.qcow2.fcntl.ioctl", side_effect=OSError(errno.EXDEV, "other fs")):
                    self.assertEqual(sha(src), sha(self.unpack(self.pack(src))))

    def test_large_sparse(self):
        src = self.raw(131072)
        with src.open("rb") as f:
            try:
                allocated = os.lseek(f.fileno(), 0, os.SEEK_HOLE)
            except OSError:
                self.skipTest("filesystem does not expose sparse extents")
            if allocated == src.stat().st_size:
                self.skipTest("filesystem treats all holes as data")
        packed = self.pack(src)
        self.assertLess(packed.stat().st_size, 4 << 20)
        result = self.unpack(packed)
        self.assertEqual(result.stat().st_size, 128 << 30)
        with src.open("rb") as a, result.open("rb") as b:
            for pos in (0, (512 << 20)-65536, 1025 << 20, 1 << 35, (128 << 30)-131072):
                self.assertEqual(os.pread(b.fileno(), 131072, pos), os.pread(a.fileno(), 131072, pos))

    def test_no_replace(self):
        src = self.raw(32)
        pack = self.pack(src)
        vol = self.private(Volume.import_qcow2(name(), pack))
        with self.assertRaises(FileExistsError):
            Volume.import_qcow2(vol.name, pack)
        before = sha(pack)
        with self.assertRaises(FileExistsError):
            vol.export_qcow2(pack)
        self.assertEqual(sha(pack), before)
        link = self.home/"link"
        link.symlink_to(pack)
        with self.assertRaises(OSError):
            Volume.import_qcow2(name(), link)
        self.assertFalse(list(self.home.glob(".copy-*")))

    def test_reject_unsupported(self):
        path = self.pack(self.raw(32))
        shadow = path.read_bytes()
        # A bad descriptor can occur after several data clusters were copied.
        for start, fmt, value in ((0, "I", 0), (4, "I", 4), (8, "Q", 104), (16, "I", 1),
                                  (20, "I", 22), (24, "Q", 129 << 30), (32, "I", 1),
                                  (36, "I", 0), (40, "Q", 1), (48, "Q", 1 << 60),
                                  (56, "I", 0), (72, "Q", 1), (72, "Q", 2), (72, "Q", 4),
                                  (72, "Q", 8), (72, "Q", 32), (100, "I", 32),
                                  (2 << 16, "Q", 65537), ((3 << 16)+8, "Q", 1 << 55),
                                  (3 << 16, "Q", (1 << 62) | 65536)):
            with self.subTest(offset=start, field=value):
                bad = bytearray(shadow)
                struct.pack_into(">"+fmt, bad, start, value)
                path.write_bytes(bad)
                disk = self.private(Volume(name()))
                with self.assertRaises(ValueError):
                    Volume.import_qcow2(disk.name, path)
                self.assertFalse((ROOT/"state"/disk.filename).exists())
        for stop in (0, 71, 103, 1 << 16, len(shadow)-1):
            path.write_bytes(shadow[:stop])
            disk = self.private(Volume(name()))
            with self.subTest(stop=stop), self.assertRaises(ValueError):
                Volume.import_qcow2(disk.name, path)

    def test_cli(self):
        src = self.raw(33)
        first = self.private(Volume(name()))
        second = self.private(Volume(name()))
        cli = ROOT/"bloodbox"
        packed = self.home/"drive.qcow2"
        copy = self.home/"disk.raw"
        run(cli, "volume", "import", first.name, src)
        run(cli, "volume", "export", first.name, packed, "--format", "qcow2")
        run(cli, "volume", "import", second.name, packed, "--format", "qcow2")
        run(cli, "volume", "export", second.name, copy)
        self.assertEqual(sha(src), sha(copy))

    @unittest.skipUnless(shutil.which("qemu-img"), "install qemu-utils for independent format checks")
    def test_independent_decoder(self):
        src = self.raw(33)
        packed = self.pack(src)
        run("qemu-img", "check", "-q", "-f", "qcow2", packed)
        run("qemu-img", "compare", "-q", "-f", "qcow2", "-F", "raw", packed, src)
        choices = [("compat=0.10,cluster_size=512", False),
                   ("compat=0.10,cluster_size=4096", True),
                   ("cluster_size=2097152", True),
                   ("cluster_size=16384,extended_l2=on", False),
                   ("cluster_size=65536,extended_l2=on", True)]
        if sys.version_info >= (3, 14):
            choices.append(("compression_type=zstd", True))
        for opts, compressed in choices:
            with self.subTest(options=opts):
                out = self.home/name()
                run("qemu-img", "convert", "-f", "raw", "-O", "qcow2",
                    "-o", opts, *(["-c"] if compressed else []), src, out)
                self.assertEqual(sha(self.unpack(out)), sha(src))

    def test_seed_validation(self):
        for options in ({"user_data": None}, {"user_data": bytes(LIMIT+1)}, {"instance_id": ""},
                        {"hostname": "a..b"}, {"hostname": "a"*64}, {"vendor_data": Path("test")}):
            disk = self.private(Volume(name()))
            with self.subTest(key=next(iter(options))), self.assertRaises(ValueError):
                Volume.nocloud(disk.name, **({"user_data": b""} | options))
            self.assertFalse((ROOT/"state"/disk.filename).exists())

    @unittest.skipUnless(shutil.which("genisoimage") and shutil.which("isoinfo"),
                         "install genisoimage for seed tests")
    def test_seed(self):
        def read(disk, key):
            return run("isoinfo", "-i", ROOT/"state"/disk.filename, "-R", "-x", "/"+key)
        user = "#cloud-config\n# café\n"
        seed = self.private(Volume.nocloud(name(), user_data=user, hostname="bloodbox.example",
            instance_id="iid-test", network_config="version: 2\n", vendor_data=b"\0\1"))
        self.assertEqual(seed.describe()["bytes"], 32 << 20)
        self.assertEqual(stat.S_IMODE((ROOT/"state"/seed.filename).stat().st_mode), 0o600)
        self.assertEqual(read(seed, "user-data"), user.encode())
        self.assertEqual(read(seed, "vendor-data"), b"\0\1")
        self.assertEqual(read(seed, "network-config"), b"version: 2\n")
        self.assertEqual(json.loads(read(seed, "meta-data")),
                         {"instance-id": "iid-test", "local-hostname": "bloodbox.example"})
        src = self.home/"config"
        src.write_text(user)
        fresh = self.private(Volume(name()))
        run(ROOT/"bloodbox", "volume", "seed", fresh.name, "--user-data", src)
        self.assertTrue(json.loads(read(fresh, "meta-data"))["instance-id"].startswith("iid-bb-"))
        self.assertEqual(read(fresh, "user-data"), user.encode())


if __name__ == "__main__":
    unittest.main()
