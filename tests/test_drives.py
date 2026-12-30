"""Full-system disk sets, same-state restoration and independent publication."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import unittest
import uuid

from bloodbox import AsyncSystem, Box, Link, ROOT, Snapshot, System, ToolError, Volume

ALPINE = ROOT/"build/systems/alpine.ext4"
MOUNT = ("set -e; for k in b c d; do mkdir /$k; mount /dev/vd$k /$k; "
         "echo $k >/$k/token; done; echo a >/root/token; sync")
READ = "cat /root/token /b/token /c/token /d/token"


def name():
    return "d-" + uuid.uuid4().hex[:16]


def delete(item):
    if item in type(item).list():
        item.delete()


@unittest.skipUnless(ALPINE.is_file() and (ROOT/"build/vmlinux-system").is_file(), "make systems")
class Drives(unittest.TestCase):
    def keep(self, item):
        self.addCleanup(delete, item)
        return item

    def before(self):
        root = self.keep(Volume.import_raw(name(), ALPINE))
        disks = [self.keep(Volume.create(name(), n)) for n in (32, 48, 64)]
        return root, disks

    def execute(self, vm, script):
        r = vm.shell(script, timeout_ms=15000)
        self.assertTrue(r["ok"], r)
        return r["stdout"]

    def test_durable(self):
        for kernel in (None, "ubuntu"):
            with self.subTest(kernel=kernel):
                self.timeline(kernel)

    def test_named_private_disks_do_not_follow_paths(self):
        root, disks = self.before()
        with System(root, kernel=None, drives=disks, disk_mode="memory") as vm:
            vm.expect(b"bb# ", timeout_ms=30000)
            self.assertTrue(vm.info()["private_disk"])
            for disk in [root, *disks]:
                disk.delete()
            self.execute(vm, MOUNT)
            saved = self.keep(vm.begin_snapshot(name()).result())
        with saved.branch(disk_mode="memory") as branch:
            saved.delete()
            self.assertTrue(branch.info()["private_disk"])
            self.assertEqual(self.execute(branch, READ), "a\nb\nc\nd\n")
            branch.mark()
            self.execute(branch, "rm /root/token /[bcd]/token; sync")
            branch.rewind()
            branch.unmark()
            copy = self.keep(branch.begin_snapshot(name()).result())
        with copy.branch(disk_mode="file") as after:
            self.assertFalse(after.info()["private_disk"])
            self.assertEqual(self.execute(after, READ), "a\nb\nc\nd\n")

    def timeline(self, kernel):
        root, disks = self.before()
        names = tuple(d.name for d in disks)
        original = "a\nb\nc\nd\n"
        with System(root, kernel=kernel, drives=disks, cpus=4) as vm:
            self.assertEqual(vm.info()["drive_sizes_mib"], [128, 32, 48, 64])
            self.assertEqual(vm.info()["drives"], list(names))
            vm.expect(b"bb# ", timeout_ms=30000)
            self.assertEqual(self.execute(vm, "for f in /sys/block/vd*/serial; do cat \"$f\"; echo; done"),
                             "bbsystem\nbbdrive1\nbbdrive2\nbbdrive3\n")
            self.execute(vm, MOUNT)
            vm.mark()
            self.execute(vm, "rm /root/token /[bcd]/token; sync")
            vm.rewind()
            vm.unmark()
            self.assertEqual(self.execute(vm, READ), original)
            saved = self.keep(vm.begin_snapshot(name()).result())
            self.assertEqual(saved.drives, names)
            self.assertIn(saved, vm.snapshots())
            with vm.template() as seed:
                def diverge(i):
                    with seed.branch(copy_disk=bool(i)) as branch:
                        self.assertEqual(branch.info()["drive_sizes_mib"], [128, 32, 48, 64])
                        self.assertEqual(self.execute(branch, READ), original)
                        self.execute(branch, f"echo {i} >>/b/token; sync")
                        branch.mark()
                        self.execute(branch, "rm /root/token /b/token /c/token /d/token; sync")
                        branch.rewind()
                        branch.unmark()
                        self.assertEqual(self.execute(branch, READ), f"a\nb\n{i}\nc\nd\n")
                        published = branch.save_disk(name(), index=1)
                        try:
                            with Box("ubuntu", volume=published) as reader:
                                self.assertEqual(reader.checked("exec", cmd="cat /data/token")["stdout"],
                                                 f"b\n{i}\n")
                        finally:
                            published.delete()
                        branch.rewind()
                        self.assertEqual(self.execute(branch, READ), original)
                with ThreadPoolExecutor(2) as pool:
                    list(pool.map(diverge, [0, 1]))
            self.assertEqual(self.execute(vm, READ), original)
        for disk in [root, *disks]:
            disk.delete()
        with saved.branch() as vm:
            self.assertEqual(self.execute(vm, READ), original)
            self.execute(vm, "echo live >/d/token; sync")
            child = self.keep(vm.begin_snapshot(name()).result())
            self.assertEqual(vm.snapshots(), sorted([saved,child], key=lambda s:s.filename))
            vm.rewind()
            self.assertEqual(self.execute(vm, READ), original)
        saved.delete()
        with child.branch() as vm:
            self.assertEqual(self.execute(vm, READ), "a\nb\nc\nlive\n")
            result = self.keep(vm.save_disk(name(), index=3))
            with self.assertRaises(ToolError):
                vm.save_disk(result.name, index=2)
        with Box(volume=result) as reader:
            self.assertEqual(reader.checked("exec", cmd="cat /data/token")["stdout"], "live\n")

    def test_repeated_source_and_link(self):
        root, disks = self.before()
        with Link() as pair, System(root, drives=[disks[0]]*3, kernel=None, link=pair.left) as vm:
            vm.expect("bb# ", timeout_ms=30000)
            self.execute(vm, "test -e /sys/class/net/eth0")
            self.execute(vm, MOUNT)
            with vm.template() as seed, seed.branch() as child:
                self.assertFalse(child.info()["network"])
                self.assertEqual(self.execute(child, READ), "a\nb\nc\nd\n")
                child.rewind()
                self.assertEqual(self.execute(child, READ), "a\nb\nc\nd\n")
        with Box(volume=disks[0]) as source:
            source.checked("exec", cmd="test ! -e /data/token")

    def test_cli_and_async(self):
        root, disks = self.before()
        published = self.keep(Volume(name()))
        args = [ROOT/"bloodbox", "system", "run", root.name,
                "mkdir /out; mount /dev/vdb /out && echo hello >/out/hello && cat /out/hello",
                "--drive", disks[0].name, "--fast", "--save-drive", "1", published.name]
        self.assertEqual(subprocess.check_output(args, text=True), "hello\n")
        async def run():
            async with AsyncSystem(root, drives=[published.name], kernel=None) as vm:
                await vm.expect("bb# ", timeout_ms=30000)
                result = await vm.shell("mkdir /data; mount /dev/vdb /data; cat /data/hello; sync")
                self.assertEqual(result["stdout"], "hello\n")
                result = self.keep(await vm.save_disk(name(), index=1))
                self.assertEqual(result.describe()["bytes"] >> 20, 32)
                snap = self.keep(await (await vm.begin_snapshot(name())))
                return snap
        snap = asyncio.run(run())
        shown = subprocess.check_output([ROOT/"bloodbox", "snapshot", "show", "system",
                                         snap.name, "--drive", published.name], text=True)
        self.assertEqual(json.loads(shown)["drives"], [published.name])

    def test_bounds_and_alignment(self):
        root, disks = self.before()
        for bad in (disks * 2, "string", ["no/path"], [""], [1]):
            with self.assertRaises(ValueError):
                System(root, drives=bad, kernel=None)
        with System(root, drives=[disks[0]], kernel=None) as vm:
            for index in (-1, 2, True, 4):
                with self.assertRaises(ValueError):
                    vm.save_disk(name(), index=index)
            self.assertFalse(vm.call("save_volume", drive=3, name=name())["ok"])
            self.assertFalse(vm.call("save_volume", drive=1 << 32, name=name())["ok"])
            self.assertFalse(vm.call("save_volume", drive=1, name="../name")["ok"])
        with self.assertRaises(ValueError):
            Snapshot("system", "x"*48, memory=512, volume="y"*48,
                     kernel="z"*48, system=True, drives=("d"*48,)*3)
