"""A disk-heavy checkpoint can share XFS/Btrfs extents without a persistent name."""
import fcntl
import os
import stat
from unittest.mock import patch
import unittest
from uuid import uuid4

from bloodbox import AsyncBox, Box, Cluster, ROOT, ToolError, Volume


def tag():
    return "file-" + uuid4().hex


class FilesystemTemplate(unittest.TestCase):
    def test_descriptor_lifetime(self):
        with Box() as parent:
            parent.write("data", "saved")
            with self.assertRaises(ValueError):
                parent.template(storage="auto")
            with parent.template() as memory:
                self.assertEqual(memory.storage, "memory")
                seals = fcntl.fcntl(memory._file.fileno(), fcntl.F_GET_SEALS)
                self.assertTrue(seals & fcntl.F_SEAL_WRITE)
            with parent.template(storage="file") as seed:
                fd = seed._file.fileno()
                self.assertEqual(seed.storage, "file")
                self.assertEqual(os.fstat(fd).st_nlink, 0)
                self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o400)
                self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
                parent.write("data", "later")
                first = seed.branch()
                self.addCleanup(first.close)
                second = seed.branch()
                self.addCleanup(second.close)
        self.assertEqual(first.read("data"), "saved")
        first.write("data", "changed")
        self.assertEqual(second.read("data"), "saved")
        first.rewind()
        self.assertEqual(first.read("data"), "saved")

    def test_training_and_failure_cleanup(self):
        with Box() as source:
            source.write("data", "start")
            with source.template(storage="file", warmup="echo step >data") as seed:
                with seed.trained(lambda vm: vm.checked("exec", cmd="echo trained >data")) as trained:
                    self.assertEqual(trained.storage, "file")
                    with trained.branch() as vm:
                        self.assertEqual(vm.read("data"), "start")
                        info = vm.info()
                        # Older host kernels record a plan but cannot apply it.
                        self.assertEqual(info["hint_pages"], trained.trained_pages if info["prefetch"] else 0)
            nonce = uuid4().hex
            path = ROOT/"state"/(".saving-" + nonce)
            with patch("sdk.commit.secrets.token_hex", return_value=nonce):
                with self.assertRaises(ToolError):
                    source.template(storage="file", warmup="exit 9")
                self.assertFalse(path.exists())
                with patch("sdk.commit.os.fchmod", side_effect=OSError("test I/O failure")):
                    with self.assertRaises(OSError):
                        source.template(storage="file")
                self.assertFalse(path.exists())
            self.assertEqual(source.read("data"), "start")

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "make storage")
    def test_volume_and_successive_file_forks(self):
        volume = Volume.create(tag(), 128)
        self.addCleanup(lambda: volume.delete() if volume in Volume.list() else None)
        with Box(volume=volume) as vm:
            vm.checked("exec", cmd="echo first >/data/tag; sync")
            branch = vm.fork(storage="file")
            self.addCleanup(branch.close)
            vm.checked("exec", cmd="echo parent >/data/tag; sync")
        volume.delete()
        self.assertEqual(branch.checked("exec", cmd="cat /data/tag")["stdout"], "first\n")
        branch.checked("exec", cmd="echo child >/data/tag; sync")
        with branch.template(storage="file") as again:
            branch.close()
            with again.branch() as last:
                self.assertEqual(last.checked("exec", cmd="cat /data/tag")["stdout"], "child\n")
                last.checked("exec", cmd="rm /data/tag; sync")
                last.rewind()
                last.checked("exec", cmd="test -s /data/tag")

    @unittest.skipUnless((ROOT/"build/vmlinux-link").exists(), "make link")
    def test_file_cluster(self):
        with Cluster(3) as group:
            for name in ("web", "cache", "db"):
                group.add(name, "alpine").write("role", name)
            with group.template(storage="file") as seed:
                child = seed.branch()
                self.addCleanup(child.close)
        for name in child.names:
            self.assertEqual(child[name].read("role"), name)
        with child.fork(storage="file") as peer:
            self.assertEqual(peer["web"].read("role"), "web")
            peer["web"].write("role", "peer")
            self.assertEqual(child["web"].read("role"), "web")


class AsyncFilesystemTemplate(unittest.IsolatedAsyncioTestCase):
    async def test_async_file_template(self):
        async with AsyncBox() as vm:
            await vm.write("value", "base")
            async with await vm.fork(storage="file") as child:
                self.assertEqual(await child.read("value"), "base")
            async with await vm.template(storage="file") as template:
                async with await template.branch() as guest:
                    self.assertEqual(await guest.read("value"), "base")


if __name__ == "__main__":
    unittest.main()
