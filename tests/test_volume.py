"""Filesystem snapshots, independent data disks and recovery with a tiny RAM cap."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import unittest
import uuid

from bloodbox import Box, ROOT
from sdk.storage import Volume, Snapshot


def key():
    return "vol-" + uuid.uuid4().hex


@unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "run make storage for data disks")
class DiskTests(unittest.TestCase):
    def volume(self, name=None, mib=128):
        v = Volume.create(name or key(), mib)
        self.addCleanup(self.remove, v)
        return v

    @staticmethod
    def remove(v):
        if v in type(v).list():
            v.delete()

    def test_inventory(self):
        for mode in ("file", "memory", None, True, "private"):
            with self.assertRaises(ValueError):
                Box(disk_mode=mode)
        for name in ("", "a.3", "..", "p/q", "b"*49):
            with self.assertRaises(ValueError):
                Volume(name)
        for size in (1, -3, 31, 131073, "128"):
            with self.assertRaises(ValueError):
                Volume.create(key(), size)
        v = self.volume()
        with self.assertRaises(FileExistsError):
            Volume.create(v.name, 32)
        self.assertIn(v, Volume.list())
        self.assertEqual(v.describe()["bytes"], 128 << 20)
        with Box() as empty:
            self.assertFalse(empty.call("save_volume", name=key())["ok"])
        self.assertEqual((ROOT/"state"/v.filename).stat().st_mode & 0o077, 0)

    def test_disk_mode_with_replaced_paths(self):
        for kernel in [None] + (["ubuntu"] if (ROOT/"build/kernels/ubuntu/initrd").is_file() else []):
            with self.subTest(kernel=kernel):
                blank = self.volume()
                base, exported = Volume(key()), Volume(key())
                for disk in (base, exported):
                    self.addCleanup(self.remove, disk)
                expected = hashlib.sha256(b"A" * (5 << 20)).hexdigest()
                with Box(volume=blank, disk_mode="file") as first:
                    self.assertFalse(first.info()["private_disk"])
                    first.checked("exec", cmd=r"head -c 5242880 /dev/zero | tr '\000' A >/data/blob")
                    first.save_volume(base.name)
                with Box(volume=base, disk_mode="memory", cpus=2, kernel=kernel) as vm:
                    self.assertTrue(vm.info()["private_disk"])
                    base.delete()
                    self.volume(name=base.name, mib=32)
                    vm.checked("exec", cmd="echo latest >/data/state && sync")
                    vm.mark()
                    for _ in range(2):
                        vm.checked("exec", cmd="rm /data/blob /data/state && sync")
                        vm.rewind()
                        self.assertEqual(vm.checked("exec", cmd="cat /data/state")["stdout"], "latest\n")
                    vm.unmark()
                    vm.trim()
                    snap = vm.begin_snapshot(key()).result()
                    self.addCleanup(self.remove, snap)
                    vm.checked("exec", cmd="rm /data/blob && sync")
                    vm.restore(snap.name)
                    self.assertTrue(vm.info()["private_disk"])
                    self.assertEqual(vm.checked("exec", cmd="sha256sum /data/blob")["stdout"].split()[0],
                                     expected)
                with snap.branch(disk_mode="memory") as restored:
                    snap.delete()
                    self.assertTrue(restored.info()["private_disk"])
                    restored.checked("exec", cmd="echo editing >/data/state && sync")
                    trial = restored.trial("rm /data/blob && sync")
                    self.assertTrue(trial["ok"], trial)
                    restored.save_volume(exported.name)
                    child = restored.begin_snapshot(key()).result()
                    self.addCleanup(self.remove, child)
                    restored.rewind()
                    self.assertEqual(restored.checked("exec", cmd="cat /data/state")["stdout"], "latest\n")
                for reader in (lambda: child.branch(disk_mode="file"), lambda: Box(volume=exported)):
                    with reader() as fresh:
                        self.assertFalse(fresh.info()["private_disk"])
                        content = fresh.checked("exec", cmd="cat /data/state && sha256sum /data/blob")
                        self.assertEqual(content["stdout"].split()[:2], ["editing", expected])
                with Box(volume=base) as replaced:
                    replaced.checked("exec", cmd="test ! -e /data/blob && test ! -e /data/state")

    def test_filesystem_export(self):
        base, branch = self.volume(mib=256), Volume(key())
        self.addCleanup(self.remove, branch)
        with Box(volume=base, memory=64) as vm:
            self.assertEqual(json.loads(vm.checked("info")["stdout"])["volume"], base.name)
            vm.checked("exec", cmd="grep -q '/data ext4 rw,nosuid,nodev' /proc/mounts && "
                       "dd if=/dev/zero of=/data/large bs=1M count=96 && echo before >/data/file",
                       timeout_ms=30000)
            self.assertFalse(vm.call("save_volume", name="../bad")["ok"])
            vm.save_volume(branch.name)
            self.assertFalse(vm.call("save_volume", name=branch.name)["ok"])
            vm.checked("exec", cmd="echo after >/data/file && rm /data/large && sync")
            with Box("ubuntu", volume=branch) as restored:
                self.assertEqual(restored.exec("cat /data/file")["stdout"], "before\n")
                digest = restored.exec("sha256sum /data/large", timeout_ms=30000)["stdout"]
                h = hashlib.sha256()
                for _ in range(96):
                    h.update(bytes(1 << 20))
                self.assertEqual(digest.split()[0], h.hexdigest())
            self.assertEqual(vm.exec("cat /data/file")["stdout"], "after\n")
        with Box(volume=base) as blank:
            blank.checked("exec", cmd="test ! -e /data/file && test ! -e /data/large")

    def test_direct_io_after_repeated_rewinds(self):
        # Bypass the guest page cache on every read so an out-of-date
        # second-stage mapping cannot hide behind restored cached data.
        original = bytes(range(256)) * 4096
        expected = hashlib.sha256(original).hexdigest()
        zeros = hashlib.sha256(bytes(len(original))).hexdigest()
        read = "dd if=/data/f iflag=direct bs=64K status=none | sha256sum"
        for mode in ("file", "memory"):
            with self.subTest(disk_mode=mode), Box("ubuntu", volume=self.volume(),
                    cpus=4, memory=128, disk_mode=mode) as vm:
                vm.put("blob", original)
                vm.checked("exec", cmd="dd if=blob of=/data/f oflag=direct bs=64K conv=fsync")
                vm.mark()
                fds = Path(f"/proc/{vm.process.pid}/fd")
                before = len(list(fds.iterdir()))
                for _ in range(12):
                    result = vm.checked("exec", cmd="dd if=/dev/zero of=/data/f oflag=direct "
                                        "bs=64K count=16 conv=notrunc,fsync status=none && " + read)
                    self.assertEqual(result["stdout"].split()[0], zeros)
                    vm.rewind()
                    self.assertEqual(vm.checked("exec", cmd=read)["stdout"].split()[0], expected)
                self.assertEqual(before, len(list(fds.iterdir())))
                vm.unmark()

    def test_rollback_and_forks(self):
        for cpus in (1, 4):
            with self.subTest(cpus=cpus):
                base = self.volume()
                checkpoint = Snapshot("ubuntu", key(), memory=128, cpus=cpus, volume=base.name)
                delta = Snapshot("ubuntu", key(), memory=128, cpus=cpus, volume=base.name)
                for snap in [checkpoint, delta]:
                    self.addCleanup(self.remove, snap)
                with Box("ubuntu", volume=base, memory=128, cpus=cpus) as vm:
                    vm.checked("exec", cmd="printf original >/data/x && printf guest >y")
                    vm.snapshot(checkpoint.name, warmup="rm /data/x && sync")
                    self.assertIn(checkpoint, Snapshot.list("ubuntu"))
                    vm.mark()
                    for i in range(3):
                        vm.checked("exec", cmd="echo modified >/data/x && sync && rm y")
                        vm.rewind()
                        self.assertEqual(vm.exec("cat /data/x y")["stdout"], "originalguest")
                    vm.unmark()
                    vm.restore(checkpoint.name)
                    vm.checked("exec", cmd="echo delta >/data/x && sync")
                    vm.snapshot(delta.name)
                    self.assertGreater(delta.describe()["bytes"], 256 << 20)
                    vm.restore(delta.name)
                    self.assertEqual(vm.exec("cat /data/x")["stdout"], "delta\n")
                    # All branches, including the memory template, own the
                    # volume contents and no longer require the blank disk.
                    base.delete()
                    with vm.template() as seed:
                        def isolated(i):
                            with seed.branch() as sibling:
                                r = sibling.exec('printf %s "$N" >/data/x && sync && cat /data/x',
                                                 env={"N": str(i)})
                                self.assertEqual(r["stdout"], str(i))
                                sibling.rewind()
                                self.assertEqual(sibling.exec("cat /data/x")["stdout"], "delta\n")
                        with ThreadPoolExecutor(max_workers=3) as pool:
                            list(pool.map(isolated, range(3)))
                    self.assertEqual(vm.exec("cat /data/x")["stdout"], "delta\n")
                with checkpoint.branch() as fresh:
                    self.assertEqual(fresh.exec("cat /data/x y")["stdout"], "originalguest")

    def test_private_template_disk_and_nested_persistence(self):
        for kernel in [None] + (["ubuntu"] if (ROOT/"build/kernels/ubuntu/initrd").is_file() else []):
            with self.subTest(kernel=kernel):
                source = self.volume(mib=128)
                name = key()
                exported = Volume(key())
                self.addCleanup(self.remove, exported)
                with Box(volume=source, memory=512, cpus=4, kernel=kernel) as root:
                    root.checked("exec", cmd="echo original >/data/old; sync")
                    seed = root.template()
                with seed:
                    source.delete()
                    with seed.branch(copy_disk=True) as copied:
                        self.assertFalse(copied.info()["private_disk"])
                        copied.checked("exec", cmd="echo test >/data/old && sync")
                        copied.rewind()
                        self.assertEqual(copied.exec("cat /data/old")["stdout"], "original\n")
                    with seed.branch() as vm:
                        self.assertTrue(vm.info()["private_disk"])
                        # Write across holes and overwrite bytes belonging to
                        # the original template before taking an inner mark.
                        data = bytes(range(251))*49152
                        digest = hashlib.sha256(data).hexdigest()
                        vm.put("blob", data)
                        vm.checked("exec", cmd="echo changed >/data/old; cp blob /data/new; sync")
                        if not kernel:
                            vm.trim()
                        vm.mark()
                        for n in range(2):
                            vm.checked("exec", cmd="rm /data/old; head -c 8192 /dev/zero >/data/new; sync")
                            vm.rewind()
                            self.assertEqual(vm.exec("cat /data/old")["stdout"], "changed\n")
                            self.assertEqual(vm.exec("sha256sum /data/new")["stdout"].split()[0], digest)
                        vm.unmark()
                        vm.save_volume(exported.name)
                        vm.snapshot(name)
                        snap = next(s for s in vm.snapshots() if s.name == name)
                        self.addCleanup(self.remove, snap)
                        with vm.fork() as nested:
                            self.assertTrue(nested.info()["private_disk"])
                            self.assertEqual(nested.exec("sha256sum /data/new")["stdout"].split()[0], digest)
                            nested.checked("exec", cmd="rm /data/new && sync")
                        vm.rewind()
                        vm.checked("exec", cmd='test ! -e /data/new && test "$(cat /data/old)" = original')
                for other in (Box(volume=exported), snap.branch()):
                    with other:
                        self.assertEqual(other.exec("cat /data/old")["stdout"], "changed\n")
                        self.assertEqual(other.exec("sha256sum /data/new")["stdout"].split()[0], digest)
