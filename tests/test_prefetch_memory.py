"""Translation prefetch on a restored VM never advances the guest or consumes I/O."""
import hashlib
import os
import unittest
from uuid import uuid4

from bloodbox import Box, AsyncBox, ROOT, System, ToolError, Volume


# A branch that was copied at the start has little shared memory left to
# prepare. Tests of that preparation ask for restore="shared".
class MemoryPrefetch(unittest.TestCase):
    def test_skip_nonresident_data(self):
        size = 48 << 20
        pattern = r"head -c 50331648 /dev/zero | tr '\000' w >file"
        with Box(memory=192, restore="shared") as source:
            if not source.info()["prefetch"]:
                self.skipTest("requires KVM_PRE_FAULT_MEMORY")
            source.checked("exec", cmd=pattern)
            with source.template(storage="file") as seed:
                # This private file belongs to this test. Eviction is
                # advisory. Validate byte budgets and content either way.
                fd = seed._file.fileno()
                os.fsync(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                with seed.branch() as vm:
                    first = vm.prepare_writes(192)
                    self.assertLessEqual(first["private_kib"]+first["skipped_kib"], 192*1024)
                    self.assertGreaterEqual(first["private_kib"]+first["skipped_kib"], size//1024)
                    partial = vm.prefetch_memory(16, resident_only=True)
                    self.assertEqual(partial["prefetched_kib"]+partial["skipped_kib"], 16*1024)
                    all_pages = vm.prepare_writes(192, resident_only=False)
                    self.assertEqual(all_pages["skipped_kib"], 0)
                    self.assertGreaterEqual(all_pages["private_kib"], size//1024)
                    sha = vm.checked("exec", cmd="sha256sum file")["stdout"].split()[0]
                    self.assertEqual(sha, hashlib.sha256(b"w"*size).hexdigest())

    @unittest.skipUnless((ROOT/"build/vmlinux-smp").exists(), "make smp")
    def test_prepared_pages_track_changes_after_snapshot_and_trim(self):
        size = 48 << 20
        image = bytearray(b"p" * size)
        name = "prepared-" + uuid4().hex

        def verify(vm, blob):
            expected = hashlib.sha256(blob).hexdigest()
            measured = vm.checked("exec", cmd="sha256sum blob")
            self.assertEqual(measured["stdout"], expected+"  blob\n")

        with Box(memory=192, cpus=4, restore="shared") as source:
            if not source.info()["prefetch"]:
                self.skipTest("requires KVM_PRE_FAULT_MEMORY")
            source.checked("exec", cmd=r"head -c 50331648 /dev/zero | tr '\000' p >blob")
            with source.template(storage="file") as seed, seed.branch() as vm:
                vm.prepare_writes(192)
                clean = vm.snapshot(name)
                try:
                    if clean["snapshot_method"] == "backing":
                        self.assertLess(clean["ram_written_bytes"], size//2)
                finally:
                    vm.delete(name)
                # Exercise a page written after tracking is re-armed, and
                # changes before and after a second preparation of the same RAM.
                for off in (size-1, 0, (17 << 20) + 111):
                    vm.checked("exec", cmd=f"printf Z | dd of=blob bs=1 seek={off} conv=notrunc 2>/dev/null")
                    image[off] = ord("Z")
                    if off == 0:
                        vm.prepare_writes(192)
                vm.snapshot(name)
                try:
                    with Box(memory=192, cpus=4, snapshot=name) as saved:
                        verify(saved, image)
                finally:
                    vm.delete(name)
                vm.checked("exec", cmd="rm blob; sync")
                vm.trim()
                vm.rewind()
                verify(vm, b"p" * size)
                vm.prepare_writes(192)
                vm.checked("exec", cmd="rm blob; sync")
                vm.trim()
                vm.rewind()
                verify(vm, b"p" * size)

    def test_write_budget_is_explicit(self):
        with Box() as vm:
            with self.assertRaises(ToolError):
                vm.prepare_writes(1)
            for f in (vm.prefetch_memory, vm.prepare_writes):
                for bad in (0, 1, None, "false"):
                    with self.assertRaises(ValueError):
                        f(8, resident_only=bad)
            for value in (0, 65537, -2, "1", True, None, 1.5):
                with self.assertRaises(ValueError):
                    vm.prepare_writes(value)
                with self.assertRaises(ValueError):
                    vm.prepare_writes(1, workers=value)
            with vm.fork() as child:
                self.assertFalse(child.call("prepare_writes")["ok"])
                self.assertFalse(child.call("prepare_writes", max_mib=0)["ok"])
                self.assertFalse(child.call("prepare_writes", max_mib=1, workers=33)["ok"])
                child.pause()
                self.assertFalse(child.call("prepare_writes", max_mib=1)["ok"])
                child.resume()
                self.assertTrue(child.exec("true")["ok"])

    @unittest.skipUnless((ROOT/"build/vmlinux-smp").exists(), "make smp")
    def test_private_writes_preserve_dirty_ram_and_nested_marks(self):
        name = "writes-" + uuid4().hex
        pattern = "head -c 67108864 /dev/zero | tr '\\000' x >block"
        def verify(vm, label):
            output = vm.checked("exec", cmd="sha256sum block; cat label")["stdout"]
            self.assertEqual(output, digest[label] + "  block\n" + label)
        digest = {v: hashlib.sha256(v.encode() + b"x" * ((64 << 20)-1)).hexdigest() for v in ("x", "y", "z")}
        with Box(memory=192, cpus=4, restore="shared") as source:
            if not source.info()["prefetch"]:
                self.skipTest("requires KVM_PRE_FAULT_MEMORY")
            source.checked("exec", cmd=pattern + "; printf x >label")
            with source.popen("printf prefix; touch ready; cat") as job:
                source.checked("exec", cmd="until test -e ready; do sleep .01; done")
                for storage in ("file", "memory"):
                    with self.subTest(storage=storage), source.template(storage=storage) as seed, seed.branch() as vm:
                        for label in ("y", "z"):
                            vm.checked("exec", cmd=f"printf {label} | dd of=block conv=notrunc 2>/dev/null; printf {label} >label")
                            if label == "y":
                                vm.mark()
                        for budget, workers in [(1, 1), (47, 2), (192, 4), (192, 32)]:
                            r = vm.prepare_writes(budget, workers=workers)
                            self.assertLessEqual(r["private_kib"], min(budget, 192)*1024)
                            self.assertGreaterEqual(r["private_kib"], min(budget, 64)*1024)
                            self.assertEqual(r["prefetched_kib"], r["private_kib"])
                            verify(vm, "z")
                        failed = vm.run_steps([dict(op="exec", cmd="rm block; exit 7")])
                        self.assertTrue(failed["rolled_back"])
                        verify(vm, "z")
                        vm.snapshot(name)
                        try:
                            with Box(memory=192, cpus=4, snapshot=name) as saved:
                                verify(saved, "z")
                                with saved.attach_process(job.id) as pipe:
                                    self.assertEqual(pipe.communicate(b"\x00snapshot").stdout, b"prefix\x00snapshot")
                        finally:
                            vm.delete(name)
                        vm.rewind()
                        verify(vm, "y")
                        vm.unmark()
                        vm.rewind()
                        verify(vm, "x")
                        with vm.attach_process(job.id) as pipe:
                            self.assertEqual(pipe.communicate(b"\x00done").stdout, b"prefix\x00done")
                verify(source, "x")
                self.assertEqual(job.communicate(b"sibling").stdout, b"prefixsibling")

    def test_validation(self):
        with Box() as fresh:
            with self.assertRaises(ToolError):
                fresh.prefetch_memory()
            self.assertEqual(fresh.exec("printf healthy")["stdout"], "healthy")
            for n in (False, 1.0, -1, 0, 65537, "8"):
                with self.assertRaises(ValueError):
                    fresh.prefetch_memory(n)
            for n in (False, 1.0, -1, 0, 33, "8"):
                with self.assertRaises(ValueError):
                    fresh.prefetch_memory(workers=n)
        with Box(prefetch=False) as vm, vm.fork() as child:
            with self.assertRaises(ToolError):
                child.prefetch_memory()
            self.assertEqual(child.exec("printf alive")["stdout"], "alive")

    @unittest.skipUnless((ROOT/"build/vmlinux-smp").exists(), "make smp")
    def test_parallel_translation_barrier(self):
        # A long contiguous extent, an unaligned budget and an idle live
        # child exercise alternating memory and execution generations.
        with Box(memory=384, cpus=8) as vm:
            if not vm.info()["prefetch"]:
                self.skipTest("KVM prefetch unavailable")
            vm.checked("exec", cmd="dd if=/dev/urandom of=blob bs=1M count=96")
            digest = vm.checked("exec", cmd="sha256sum blob")["stdout"]
            with vm.popen("cat") as p, vm.template() as seed, seed.branch() as child:
                self.assertFalse(child.call("prefetch_memory", workers=0)["ok"])
                self.assertFalse(child.call("prefetch_memory", workers=33)["ok"])
                process = child.attach_process(p.id)
                for n in (2, 4, 8, 32, 1, 5, 3):
                    before = child.processes()
                    # A zero-filled shmem hole can acquire physical storage
                    # during the previous guest run. Compare on the same
                    # stopped extent map, before the next guest instruction.
                    expected = child.prefetch_memory(workers=1)["prefetched_kib"]
                    self.assertGreater(expected, 96 * 1024)
                    self.assertEqual(child.prefetch_memory(85, workers=n)["prefetched_kib"], 85 * 1024)
                    self.assertEqual(child.prefetch_memory(workers=n)["prefetched_kib"], expected)
                    self.assertEqual(child.processes(), before)
                    self.assertEqual(process.communicate(str(n).encode()).stdout, str(n).encode())
                    self.assertEqual(child.checked("exec", cmd="sha256sum blob")["stdout"], digest)
                    child.checked("exec", cmd="rm blob")
                    child.rewind()
                self.assertEqual(p.communicate(b"parent").stdout, b"parent")

    def test_sized_windows_and_rewind(self):
        with Box(memory=256, restore="shared") as vm:
            if not vm.info()["prefetch"]:
                self.skipTest("requires KVM_PRE_FAULT_MEMORY")
            vm.checked("exec", cmd="dd if=/dev/zero of=blob bs=1M count=48 2>/dev/null")
            # Long zero runs in RAM are absent from this snapshot.
            with vm.template() as sparse, sparse.branch() as vm2:
                holes = vm2.prefetch_memory()["prefetched_kib"]
            vm.checked("exec", cmd=r"head -c 50331648 /dev/zero | tr '\000' x >blob")
            digest = hashlib.sha256(b"x" * (48 << 20)).hexdigest()
            with vm.popen("cat") as p:
                self.assertEqual(p.io(b"bytes", wait_ms=0, limit=1, max_bytes=0).accepted, 5)
                with vm.template() as seed, seed.branch() as child:
                    child.pause()
                    self.assertFalse(child.call("prefetch_memory")["ok"])
                    child.resume()
                    before = child.processes()
                    self.assertFalse(child.call("prefetch_memory", max_mib=0)["ok"])
                    self.assertEqual(child.prefetch_memory(1)["prefetched_kib"], 1024)
                    self.assertGreater(child.prefetch_memory()["prefetched_kib"], holes + 32*1024)
                    self.assertEqual(child.processes(), before)
                    pending = child.attach_process(p.id)
                    self.assertEqual(pending.communicate().stdout, b"bytes")
                    child.checked("exec", cmd="printf changed >blob")
                    child.prefetch_memory()
                    self.assertEqual(child.read("blob"), "changed")
                    child.rewind()
                    self.assertEqual(child.checked("exec", cmd="sha256sum blob")["stdout"].split()[0], digest)
                    self.assertEqual(pending.communicate().stdout, b"bytes")
                self.assertEqual(p.communicate().stdout, b"bytes")

    @unittest.skipUnless((ROOT/"build/systems/alpine.ext4").is_file() and
                         (ROOT/"build/vmlinux-system").is_file(), "make systems")
    def test_system_disk_is_outside_ram(self):
        v = Volume.import_raw("prefetch-"+uuid4().hex, ROOT/"build/systems/alpine.ext4")
        self.addCleanup(v.delete)
        with System(v, memory=128, kernel=None) as machine:
            machine.expect(b"bb# ", timeout_ms=30000)
            self.assertTrue(machine.shell("printf hello >/test; sync")["ok"])
            with machine.fork() as child:
                if not child.info()["prefetch"]:
                    self.skipTest("requires KVM_PRE_FAULT_MEMORY")
                amount = child.prefetch_memory()["prefetched_kib"]
                self.assertTrue(0 < amount <= 128*1024)
                self.assertEqual(child.prepare_writes(256)["private_kib"], amount)
                self.assertEqual(child.shell("cat /test")["stdout"], "hello")


class AsyncPrefetch(unittest.IsolatedAsyncioTestCase):
    async def test_async_named(self):
        name = "prefetch-" + uuid4().hex
        async with AsyncBox() as vm:
            await vm.write("token", "before")
            await vm.snapshot(name)
            try:
                await vm.write("token", "after")
                await vm.restore(name)
                if (await vm.info())["prefetch"]:
                    self.assertEqual((await vm.prefetch_memory(4, workers=4))["prefetched_kib"], 4096)
                    r = await vm.prepare_writes(4, workers=4, resident_only=True)
                    self.assertEqual(r["private_kib"]+r["skipped_kib"], 4096)
                self.assertEqual(await vm.read("token"), "before")
            finally:
                await vm.delete(name)
