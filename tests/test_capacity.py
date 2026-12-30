"""Large x86 guests and disk geometry, with small inputs in the routine suite."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bench.capacity import memory, raw_disk, tag
from bloodbox import Box, ROOT, Snapshot, Volume
from sdk.storage import Profile, _raw_extents


LARGE = os.environ.get("BLOODBOX_TEST_LARGE") == "1"
SMP = (ROOT / "build/vmlinux-smp").is_file()
SYSTEM = (ROOT / "build/systems/alpine.ext4").is_file() and (ROOT / "build/vmlinux-system").is_file()


class Limits(unittest.TestCase):
    def test_inventory(self):
        for count in (9, 10, 19, 20, 25, 30, 31, 32):
            v = Snapshot("alpine", tag(), memory=65536, cpus=count)
            self.assertIn(f".65536+{count}.", v.filename)
            self.assertEqual(Profile("alpine", 65536, count).cpus, count)
        for memory_mib, cpus in ((65537, 1), (64, 33), (64, 0), (64, True), (True, 1)):
            with self.assertRaises(ValueError):
                Snapshot("alpine", "test", memory=memory_mib, cpus=cpus)
            with self.assertRaises(ValueError):
                Profile("alpine", memory_mib, cpus)

    def test_sparse_disk_copy(self):
        # Exercise the cross-filesystem path even on a reflink-capable host.
        size = 33 << 20
        with tempfile.TemporaryDirectory(dir=ROOT/"build") as directory:
            src = Path(directory)/"source"
            dst = Path(directory)/"out"
            with src.open("wb") as fd:
                fd.truncate(size)
                for pos in (0, (4 << 20) - 3, size - 5):
                    os.pwrite(fd.fileno(), b"hello", pos)
            with src.open("rb") as f:
                extents = list(_raw_extents(f.fileno(), size))
            with patch("sdk.storage.fcntl.ioctl", side_effect=OSError(errno.EXDEV, "cross-device")), \
                    patch("sdk.storage.os.pread", wraps=os.pread) as read:
                disk = Volume.import_raw(tag(), src)
                try:
                    disk.export_raw(dst)
                finally:
                    disk.delete()
                copied = sum(call.args[1] for call in read.call_args_list)
                self.assertLessEqual(copied, 2 * size)
                if sum(b-a for a,b in extents) < 1 << 20:
                    self.assertLess(copied, 2 << 20)
            with src.open("rb") as a, dst.open("rb") as b:
                while data := a.read(1 << 20):
                    self.assertEqual(data, b.read(len(data)))
                self.assertEqual(b.read(1), b"")
            with patch("sdk.storage.os.lseek", side_effect=OSError(errno.EINVAL, "unsupported")):
                self.assertEqual(list(_raw_extents(123, size)), [(0, size)])

    @unittest.skipUnless(SMP, "make smp")
    def test_extended_registers_and_inventory(self):
        # The ninth vCPU is the first with registers stored after the disks.
        for n in (9, 32):
            with self.subTest(cpus=n), Box(cpus=n, memory=128) as vm:
                self.assertEqual(vm.checked("exec", cmd="nproc")["stdout"], f"{n}\n")
                vm.write("token", "clean")
                vm.mark()
                try:
                    vm.write("token", "dirty")
                    reply = vm.exec_many(["echo inner >token", "exit 2"])
                    self.assertTrue(reply["rolled_back"])
                    self.assertEqual(vm.read("token"), "dirty")
                    vm.rewind()
                    self.assertEqual(vm.read("token"), "clean")
                finally:
                    vm.unmark()
                # 32 vCPUs can share a few host CPUs here.
                item = vm.begin_snapshot(tag(), warmup="cat token", timeout_ms=60000).result()
                try:
                    self.assertIn(item, vm.snapshots())
                    with item.branch() as child:
                        self.assertEqual(child.read("token"), "clean")
                        self.assertEqual(child.checked("exec", cmd="nproc")["stdout"], f"{n}\n")
                    # An incomplete trailer must be rejected before resuming.
                    path = ROOT / "state" / item.filename
                    with path.open("r+b") as f:
                        f.truncate(path.stat().st_size - 1)
                    self.assertFalse(vm.call("restore", name=item.name)["ok"])
                finally:
                    item.delete()

    @unittest.skipUnless(SMP and (ROOT/"build/python.sqfs").is_file(), "make smp dev-images")
    def test_live_hash(self):
        self.assertEqual(memory(None, 12, 512, 16)["full_hash_checks"], 10)

    @unittest.skipUnless(LARGE and SYSTEM, "large disk test requires make verify")
    def test_maximum_sparse_disk(self):
        result = raw_disk(None, 12, 131072, 4, "memory", ram=256)
        self.assertEqual(result["last_block"], (1 << 25)-1)
        self.assertGreater(result["verified_blocks"], 32)
