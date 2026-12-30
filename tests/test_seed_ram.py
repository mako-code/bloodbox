"""The original Linux machine and its descendants must own independent timelines."""
import fcntl
import mmap
import os
import sys
import unittest
import uuid

from bloodbox import AsyncBox, Box, ROOT, ToolError


@unittest.skipUnless(sys.platform == "linux", "Linux RAM templates")
class SeedRam(unittest.TestCase):
    def test_one_file_sealed_once(self):
        for transport in ("shared", "pipe"):
            with self.subTest(transport=transport), Box(seedable=True, transport=transport) as vm:
                self.assertTrue(vm.info()["seedable"])
                initial = os.fstat(vm._seed_ram_fd)
                self.assertEqual(initial.st_nlink, 0)
                self.assertGreater(initial.st_size, 64 << 20)
                vm.write("x", "initial")
                vm.checked("shell", source="n=14")
                with vm.seal_template() as seed:
                    self.assertIsNone(vm._seed_ram_fd)
                    self.assertEqual(seed.storage, "memory")
                    self.assertFalse(vm.info()["seedable"])
                    fd = seed._file.fileno()
                    sealed = os.fstat(fd)
                    self.assertEqual((initial.st_dev, initial.st_ino), (sealed.st_dev, sealed.st_ino))
                    mask = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL
                    self.assertEqual(fcntl.fcntl(fd, fcntl.F_GET_SEALS) & mask, mask)
                    with self.assertRaises(PermissionError):
                        os.pwrite(fd, b"x", 0)
                    with self.assertRaises(ValueError):
                        vm.seal_template()
                    vm.write("x", "source")
                    vm.checked("shell", source="n=35")
                    with seed.branch() as a, seed.branch() as b:
                        a.write("x", "child")
                        self.assertEqual(b.read("x"), "initial")
                        self.assertEqual(a.shell("echo $n")["stdout"], "14\n")
                        self.assertEqual(vm.read("x"), "source")
                        self.assertEqual(vm.shell("echo $n")["stdout"], "35\n")
                        self.assertFalse(b.info()["seedable"])
                        with self.assertRaises(ValueError):
                            b.seal_template()
                vm.rewind()
                self.assertEqual(vm.read("x"), "initial")
                self.assertEqual(vm.shell("echo $n")["stdout"], "14\n")

    def test_marks_trials_and_preconditions(self):
        with self.assertRaises(ValueError):
            Box(seedable=1)
        for opts in (dict(snapshot="no"), dict(volume="no"), dict(sparse_ram=True),
                     dict(page_policy="huge"), dict(_link_side=1)):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                Box(seedable=True, **opts)
        with Box() as vm:
            self.assertFalse(vm.info()["seedable"])
            with self.assertRaises(ValueError):
                vm.seal_template()
        with Box("ubuntu", seedable=True) as vm:
            with self.assertRaises(ValueError):
                vm.call("seal_template")
            vm.pause()
            with self.assertRaises(ToolError):
                vm.seal_template()
            vm.resume()
            vm.write("x", "first")
            vm.mark()
            with self.assertRaises(ToolError):
                vm.seal_template()
            vm.write("x", "other")
            vm.rewind()
            vm.unmark()
            vm.trim()
            with vm.savepoint():
                with self.assertRaises(ToolError):
                    vm.seal_template()
                vm.write("x", "changed")
                with vm.savepoint():
                    vm.write("x", "nested")
                self.assertEqual(vm.read("x"), "changed")
            self.assertTrue(vm.trial("echo discarded >x")["ok"])
            self.assertEqual(vm.read("x"), "first")
            with vm.seal_template() as seed, seed.branch() as child:
                for branch in (vm, child):
                    with branch.savepoint():
                        branch.write("x", "new")
                        self.assertTrue(branch.trial("echo discarded >x")["ok"])
                        self.assertEqual(branch.read("x"), "new")
                    self.assertEqual(branch.read("x"), "first")
                    branch.write("x", "last")
                    branch.rewind()
                    self.assertEqual(branch.read("x"), "first")

    def test_copy_before_seal_and_snapshot_after(self):
        before, after = ["seal-" + uuid.uuid4().hex for _ in range(2)]
        cpus = 4 if (ROOT / "build/vmlinux-smp").is_file() else 1
        with Box(cpus=cpus, memory=384, seedable=True) as vm:
            vm.write("saved", "before")
            with vm.template(warmup="echo hidden >saved") as regular:
                with regular.branch() as trained:
                    self.assertEqual(trained.read("saved"), "before")
            self.assertTrue(vm.snapshot(before, track_changes=True)["tracking"])
            try:
                vm.write("saved", "sealed")
                with vm.seal_template() as seed:
                    vm.write("saved", "after")
                    vm.snapshot(after)
                    try:
                        vm.rewind()
                        self.assertEqual(vm.read("saved"), "sealed")
                        vm.restore(before)
                        self.assertEqual(vm.read("saved"), "before")
                        vm.restore(after)
                        self.assertEqual(vm.read("saved"), "after")
                    finally:
                        vm.delete(after)
                    with seed.branch() as child:
                        self.assertEqual(child.read("saved"), "sealed")
                        with child.template(storage="file") as file, file.branch() as other:
                            self.assertEqual(other.read("saved"), "sealed")
            finally:
                vm.delete(before)

    def test_lifetime(self):
        with Box(seedable=True) as vm:
            vm.info()
            vm.stop()
            self.assertIsNone(vm._seed_ram_fd)
            vm.boot()
            self.assertFalse(vm.info()["seedable"])
            with self.assertRaises(ValueError):
                vm.seal_template()
        with Box(seedable=True) as vm:
            vm.write("x", "persistent")
            seed = vm.seal_template()
        with seed:
            child = seed.branch()
        with child:
            self.assertEqual(child.read("x"), "persistent")
            child.write("x", "temporary")
            child.rewind()
            self.assertEqual(child.read("x"), "persistent")

    def test_refused_seal_stops_vm(self):
        # A second shared writable mapping prevents F_SEAL_WRITE. No VM
        # may be allowed to continue on the replaced address range.
        with Box(seedable=True) as vm:
            vm.write("x", "initial")
            with mmap.mmap(vm._seed_ram_fd, 4096, flags=mmap.MAP_SHARED):
                with self.assertRaisesRegex(ToolError, "VM stopped"):
                    vm.seal_template()
            self.assertIsNone(vm._seed_ram_fd)
            self.assertEqual(vm.info()["state"], "stopped")
            self.assertFalse(vm.call("ping")["ok"])
            vm.boot()
            self.assertTrue(vm.checked("ping")["ok"])
            self.assertFalse(vm.info()["seedable"])

    def test_burst_boundary_and_park(self):
        name = "seal-" + uuid.uuid4().hex
        with Box(seedable=True, transport="shared", burst_us=64) as vm:
            for n in range(32):
                vm.write("x", str(n))
            with vm.seal_template() as seed, seed.branch() as child:
                self.assertEqual(child.read("x"), "31")
                vm.write("x", "end")
                self.assertEqual(child.read("x"), "31")
                vm.rewind()
                self.assertEqual(vm.read("x"), "31")
        with Box(seedable=True) as vm:
            vm.write("x", "parked")
            vm.park(name)
            try:
                self.assertIsNone(vm._seed_ram_fd)
                vm.restore(name)
                self.assertFalse(vm.info()["seedable"])
                self.assertEqual(vm.read("x"), "parked")
            finally:
                vm.delete(name)

    @unittest.skipUnless((ROOT/"build/python-ready-dax.erofs").is_file()
                         and (ROOT/"build/vmlinux-direct").is_file(), "make python-ready-direct")
    def test_dax_heap_across_seal_and_training(self):
        for options in (dict(ram_readahead=1), dict(ram_readahead=True, prefetch=False),
                        dict(ram_readahead=True, page_policy="huge")):
            with self.assertRaises(ValueError):
                Box(**options)
        with Box("python-ready-dax", memory=256, seedable=True, ram_readahead=True) as vm:
            self.assertTrue(vm.info()["direct"])
            vm.checked("python", source="import zlib; buf = bytearray(b'X') * (24 << 20)")
            import zlib
            expected = str(zlib.crc32(b"X"*(24 << 20))) + "\n"
            scan = "print(zlib.crc32(buf))"
            with vm.seal_template() as seed, seed.branch() as child:
                for branch in (vm, child):
                    self.assertTrue(branch.ram_readahead)
                    self.assertEqual(branch.python(scan)["stdout"], expected)
                    branch.checked("python", source="buf[::4096] = b'Z' * (len(buf)//4096)")
                    self.assertNotEqual(branch.python(scan)["stdout"], expected)
                    branch.rewind()
                    self.assertEqual(branch.python(scan)["stdout"], expected)
                with seed.trained(lambda b: b.python("buf[0] = 76")) as trained:
                    with trained.branch() as candidate:
                        self.assertTrue(candidate.ram_readahead)
                        self.assertEqual(candidate.python(scan)["stdout"], expected)

    @unittest.skipUnless((ROOT/"build/kernels/ubuntu/initrd").is_file(), "make compat")
    def test_balloon_and_distribution_kernel(self):
        with Box("ubuntu", kernel="ubuntu", memory=512, cpus=2, seedable=True) as vm:
            vm.write("x", "saved")
            vm.balloon(16, wait_ms=15000)
            with vm.seal_template() as seed, seed.branch() as child:
                for branch in (vm, child):
                    self.assertEqual(branch.info()["balloon"]["actual_pages"], 16*256)
                    branch.balloon(0, wait_ms=15000)
                    branch.write("x", "modified")
                    branch.rewind()
                    self.assertEqual(branch.info()["balloon"]["actual_pages"], 16*256)
                    self.assertEqual(branch.read("x"), "saved")

    @unittest.skipUnless((ROOT / "build/vmlinux-smp").is_file(), "make smp")
    def test_high_memory_and_extra_cpu_state(self):
        with Box(cpus=16, memory=4096, seedable=True) as vm:
            vm.checked("exec", cmd="test $(nproc) = 16 && echo ready >x")
            if vm.info()["prefetch"]:
                reply = vm.populate_memory(8, offset_mib=3068)
                self.assertEqual(reply["prefetched_kib"], 8192)
            with vm.seal_template() as seed, seed.branch() as child:
                for branch in (vm, child):
                    branch.checked("exec", cmd="test $(nproc) = 16 && echo new >x")
                    branch.rewind()
                    self.assertEqual(branch.read("x"), "ready\n")

    def test_explicit_reservation(self):
        for seedable in (True, False):
            with self.subTest(seedable=seedable), Box(memory=192, seedable=seedable) as vm:
                vm.write("x", "initial")
                for size, offset, workers in ((0, 0, 1), (64, 129, 1), (True, 1, 1), (1, -1, 1),
                                              (1, 0, 0), (1, 0, 33), (1, False, 4)):
                    with self.assertRaises(ValueError):
                        vm.populate_memory(size, offset_mib=offset, workers=workers)
                for params in ({}, dict(max_mib=1, offset_mib=192), dict(max_mib=193),
                               dict(max_mib=1, offset_mib=2**64-1), dict(max_mib=1, workers=0)):
                    self.assertFalse(vm.call("populate_memory", **params)["ok"])
                if vm.info()["prefetch"]:
                    reply = vm.populate_memory(192, workers=32)
                    self.assertEqual(reply["populated_kib"], 192*1024)
                    self.assertEqual(reply["prefetched_kib"], 192*1024)
                    self.assertEqual(vm.read("x"), "initial")
                    vm.mark()
                    with self.assertRaises(ToolError):
                        vm.populate_memory(1)
                    vm.unmark()
                    vm.trim()
                    with vm.template() as seed, seed.branch() as branch:
                        with self.assertRaises(ToolError):
                            branch.populate_memory(1)
                        self.assertEqual(branch.read("x"), "initial")


@unittest.skipUnless(sys.platform == "linux", "Linux RAM templates")
class AsyncSeedRam(unittest.IsolatedAsyncioTestCase):
    async def test_async_lifetime(self):
        async with AsyncBox(seedable=True) as vm:
            await vm.write("x", "before")
            if (await vm.info())["prefetch"]:
                reply = await vm.populate_memory(2, offset_mib=26)
                self.assertEqual(reply["populated_kib"], 2048)
            async with await vm.seal_template() as seed:
                await vm.write("x", "after")
                async with await seed.branch() as child:
                    self.assertEqual(await child.read("x"), "before")
                await vm.rewind()
                self.assertEqual(await vm.read("x"), "before")
