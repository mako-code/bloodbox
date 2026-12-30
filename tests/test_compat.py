"""Distribution bzImage guest, Virtio disks and the controller queue."""
from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from bloodbox import Box, ROOT, Snapshot, System, Volume


def command(*args):
    return json.loads(subprocess.check_output([ROOT/"bloodbox", *args], text=True))


def name():
    return "kt-" + uuid.uuid4().hex


def delete(item):
    if item in type(item).list():
        item.delete()


@unittest.skipUnless((ROOT/"build/kernels/ubuntu/initrd").is_file(), "run make compat")
class ConventionalDevices(unittest.TestCase):
    def test_fragmented_host_boot_and_restore(self):
        # Exercise 4 KiB pages explicitly without changing the host allocator.
        # An odd size also covers the last partial prefetch window.
        for size, cpus in ((257, 1), (512, 4)):
            with self.subTest(memory=size,cpus=cpus), Box(
                    "alpine",kernel="ubuntu",memory=size,cpus=cpus,page_policy="small") as vm:
                details = vm.info()
                self.assertEqual(details["page_policy"], "small")
                if details["prefetch"]:
                    self.assertGreater(details["hint_us"], 0)
                pid = vm.process.pid
                fd = Path(f"/proc/{pid}/fd")
                timers = Path(f"/proc/{pid}/timers")
                timer_ids = [line for line in timers.read_text().splitlines()
                             if line.startswith("ID:")] if timers.exists() else None
                def check_boot():
                    cmd = ("! grep -qw nokaslr /proc/cmdline && "
                           "test $(nproc) = %d && cat /proc/sys/kernel/random/boot_id" % cpus)
                    return uuid.UUID(vm.checked("exec",cmd=cmd)["stdout"].strip())
                original = check_boot()
                vm.write("token","kept")
                baseline = len(list(fd.iterdir()))
                with vm.fork() as child:
                    self.assertEqual(child.read("token"),"kept")
                    child.write("token","fork")
                    self.assertEqual(vm.read("token"),"kept")
                vm.stop()
                vm.boot()
                self.assertNotEqual(check_boot(), original)
                self.assertTrue(vm.exec("test ! -e token")["ok"])
                self.assertEqual(len(list(fd.iterdir())),baseline)
                if timer_ids is not None:
                    self.assertLessEqual(len(timer_ids),2)
                    self.assertEqual([line for line in timers.read_text().splitlines()
                                      if line.startswith("ID:")],timer_ids)

    def test_import_kernel_and_separate_boot_initramfs(self):
        profile = name()
        source = ROOT/"build/kernels/ubuntu"
        with tempfile.TemporaryDirectory(dir=ROOT/"build") as directory:
            tmp = Path(directory)
            with (source/"initrd").open("rb") as f:
                module = subprocess.check_output(
                    ["cpio", "--quiet", "-i", "--to-stdout", "module00.ko"], stdin=f)
            self.assertTrue(module.startswith(b"\x7fELF"))
            (tmp/"overlay.ko").write_bytes(module)
            (tmp/"marker").write_text("serial")
            # A deliberately separate early userspace. With no /init Linux
            # continues directly to the root filesystem.
            initrd = subprocess.check_output(
                ["cpio", "--quiet", "-o", "-H", "newc", "--owner=0:0"], cwd=tmp, input=b"marker\n")
            (tmp/"boot.cpio").write_bytes(initrd)
            result = command("kernel", "import", profile, source/"vmlinuz",
                             "--module", tmp/"overlay.ko", "--boot-initrd", tmp/"boot.cpio")
            self.addCleanup(shutil.rmtree, ROOT/"build/kernels"/profile)
            self.assertEqual(result["imported"], profile)
            info = next(k for k in command("kernel", "list") if k["name"] == profile)
            self.assertEqual(info["boot_initrd_bytes"], len(initrd))
            with Box(kernel=profile) as vm:
                self.assertEqual(vm.checked("exec", cmd="id -u")["stdout"], "1000\n")
            if (ROOT/"build/systems/alpine.ext4").is_file():
                disk = Volume.import_raw(name(), ROOT/"build/systems/alpine.ext4")
                self.addCleanup(delete, disk)
                with System(disk, kernel=profile, boot_args="quiet bb_extra=one") as vm:
                    vm.expect("bb# ", timeout_ms=30000)
                    self.assertIn("bb_extra=one", vm.shell("cat /proc/cmdline")["stdout"])
                    self.assertEqual(vm.shell("cat /proc/1/comm")["stdout"], "init\n")

    def test_features(self):
        self.assertIn("ubuntu", {k["name"] for k in command("kernel", "list")})
        for option in ("", "a.b", "bad/path", "a" * 49):
            with self.assertRaises(ValueError):
                Box(kernel=option)
        with self.assertRaises(ValueError):
            Box(kernel="ubuntu", memory=128)
        with self.assertRaises(ValueError):
            Box("docker", docker=True, kernel="ubuntu")
        with Box("alpine", kernel="ubuntu", memory=256) as vm:
            self.assertEqual(vm.info()["kernel"], "ubuntu")
            result = vm.checked("exec", cmd="""set -eu
                test ! -e /dev/mem && test ! -e /dev/bloodbox && test ! -e /dev/bbchannel
                test "$(id -u)" = 1000
                test "$(uname -r)" = 7.0.0-56-generic
                test "$(cat /sys/block/vda/serial)" = bbroot
                test "$(cat /sys/block/vdb/serial)" = bbchannel
                grep -E '^Cap(Inh|Prm|Eff|Bnd|Amb):' /proc/self/status """)
            self.assertEqual([int(line.split()[1], 16) for line in result["stdout"].splitlines()],
                             [0] * 5)
            self.assertGreaterEqual(vm.trim()["discarded_zero_kib"], 0)
            self.assertFalse(vm.call("tune", warmup="true")["ok"])
            vm.checked("ping")

    def test_frame_boundaries(self):
        with Box("ubuntu", cpus=4, kernel="ubuntu") as vm:
            for n in (0, 1, 443, 444, 445, 471, 472, 473, 511, 512, 513,
                      4095, 4096, 4097, 65535, 65536, 262143, 262144):
                data = os.urandom(n)
                with self.subTest(n=n):
                    vm.write("a", data)
                    self.assertEqual(vm.read("a", binary=True), data)
                    r = vm.exec(["sh", "-c", "cat; cat a >&2"], stdin=data, base64=True, limit=262144)
                    self.assertTrue(r["ok"], r.get("error"))
                    for stream in ("stdout", "stderr"):
                        self.assertEqual(base64.b64decode(r[stream]), data)
                    if 5 <= n <= 65535:
                        r = vm.exec("true " + "x" * (n - 5))
                        self.assertTrue(r["ok"], r)
            data = os.urandom((3 << 20) + 71)
            vm.put("big.bin", data)
            self.assertEqual(vm.get("big.bin"), data)
            self.assertEqual(vm.exec("sleep 2", timeout_ms=100)["code"], 124)
            vm.checked("ping")

    def test_virtio_checkpoint(self):
        tree = tempfile.TemporaryDirectory(dir=ROOT/"build")
        self.addCleanup(tree.cleanup)
        source = Path(tree.name)
        (source/"project").write_text("committed")
        project = name()
        subprocess.run([ROOT/"bloodbox", "pack", project, "--directory", source],
                       check=True, capture_output=True)
        self.addCleanup((ROOT/f"build/workspaces/{project}.sqfs").unlink, missing_ok=True)
        volume = Volume.create(name(), 128)
        exported = Volume(name())
        snap = Snapshot("ubuntu", name(), 512, 4, project, volume.name, kernel="ubuntu")
        delta = Snapshot("ubuntu", name(), 512, 4, project, volume.name, kernel="ubuntu")
        for item in (volume, exported, snap, delta):
            self.addCleanup(delete, item)
        payload = os.urandom(2 << 20)
        digest = hashlib.sha256(payload).hexdigest()
        cmd = "test $(cat project) = committed && sha256sum /data/blob"
        with Box("ubuntu", cpus=4, workspace=project, kernel="ubuntu", volume=volume) as vm:
            self.assertEqual(vm.read("project"), "committed")
            vm.put("file", payload)
            vm.checked("exec", cmd="cp file /data/blob && sync && test $(nproc) = 4")
            vm.mark()
            for i in range(3):
                vm.checked("exec", cmd="rm /data/blob && sync && echo modified >project")
                vm.rewind()
                self.assertEqual(vm.checked("exec", cmd=cmd)["stdout"].split()[0], digest)
            vm.unmark()
            vm.snapshot(snap.name, warmup="rm /data/blob && sync")
            self.assertIn(snap, vm.snapshots())
            with vm.template() as seed:
                def branch(i):
                    with seed.branch() as child:
                        self.assertEqual(child.info()["kernel"], "ubuntu")
                        child.checked("exec", cmd=f"echo {i} >/data/blob && sync")
                        child.rewind()
                        self.assertEqual(child.checked("exec", cmd=cmd)["stdout"].split()[0], digest)
                        self.assertEqual(child.get("file"), payload)
                with ThreadPoolExecutor(max_workers=3) as executor:
                    list(executor.map(branch, range(3)))
            self.assertEqual(vm.checked("exec", cmd=cmd)["stdout"].split()[0], digest)
        volume.delete()
        with snap.branch() as vm:
            self.assertGreater(vm.info()["hint_pages"], 0)
            vm.save_volume(exported.name)
            vm.checked("exec", cmd="cat /usr/bin/ls >binary && echo delta >/data/other && sync")
            vm.snapshot(delta.name)
            vm.rewind()
            vm.checked("exec", cmd="test ! -e /data/other")
        snap.delete()
        with delta.branch() as vm:
            vm.checked("exec", cmd="cmp binary /usr/bin/ls && test $(cat /data/other) = delta")
            self.assertEqual(vm.checked("exec", cmd=cmd)["stdout"].split()[0], digest)
        if (ROOT/"build/vmlinux-storage").exists():
            with Box("alpine", volume=exported) as vm:
                self.assertEqual(vm.exec("sha256sum /data/blob")["stdout"].split()[0], digest)

    def test_cli_and_live_state(self):
        snapshot = Snapshot("alpine", name(), memory=512, kernel="ubuntu")
        self.addCleanup(delete, snapshot)
        result = command("snapshot", "create", "alpine", snapshot.name, "--kernel", "ubuntu",
                         "--setup", "echo ready >test")
        self.assertEqual(result["kernel"], "ubuntu")
        self.assertTrue(command("snapshot", "verify", "alpine", snapshot.name)["verified"])
        with snapshot.branch() as vm:
            self.assertEqual(vm.read("test"), "ready\n")
            vm.mark()
            vm.write("test", "attempt")
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.read("test"), "ready\n")
        command("snapshot", "delete", "alpine", snapshot.name)
