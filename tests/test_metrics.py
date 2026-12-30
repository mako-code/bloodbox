"""KVM counters are observational and belong to one controller and instance."""
import os
import time
import unittest
from uuid import uuid4

from bloodbox import AsyncBox, Box, ROOT, System, ToolError, Volume


class Metrics(unittest.TestCase):
    def test_idle_sampling_and_instance_boundaries(self):
        with Box() as vm:
            vm.write("token", "initial")
            vm.mark()
            vm.pause()
            before = vm.metrics()
            self.assertGreater(before["elapsed_us"], 0)
            self.assertGreater(before["cpu_us"], 0)
            fd_dir = f"/proc/{vm.process.pid}/fd"
            descriptors = len(os.listdir(fd_dir))
            time.sleep(.025)
            for _ in range(128):
                last = vm.metrics()
                self.assertEqual(last["instance"], before["instance"])
                self.assertEqual(last.get("vcpu"), before.get("vcpu"))
            self.assertEqual(len(os.listdir(fd_dir)), descriptors)
            self.assertGreaterEqual(last["elapsed_us"], before["elapsed_us"] + 20000)
            self.assertGreater(last["cpu_us"], before["cpu_us"])
            vm.resume()
            vm.write("token", "new")
            vm.rewind()
            self.assertEqual(vm.read("token"), "initial")
            after = vm.metrics()
            self.assertEqual(after["instance"], before["instance"])
            if "vcpu" in before:
                self.assertGreater(after["vcpu"]["exits"], before["vcpu"]["exits"])
            vm.unmark()
            vm.stop()
            with self.assertRaises(ToolError):
                vm.metrics()
            vm.boot()
            fresh = vm.metrics()
            self.assertGreater(fresh["instance"], before["instance"])
            self.assertGreater(fresh["cpu_us"], after["cpu_us"])

    def test_live_snapshot_counters_stay_local(self):
        name = "metrics-" + uuid4().hex
        with Box(transport="pipe") as vm:
            vm.write("token", "base")
            vm.snapshot(name)
            try:
                saved = vm.metrics()
                vm.write("token", "parent")
                vm.restore(name)
                self.assertEqual(vm.read("token"), "base")
                restored = vm.metrics()
                self.assertNotEqual(saved["instance"], restored["instance"])
                self.assertGreater(restored["elapsed_us"], saved["elapsed_us"])
                with vm.fork() as child:
                    first = child.metrics()
                    child.checked("exec", cmd="printf changed >token")
                    second = child.metrics()
                    self.assertEqual(first["instance"], second["instance"])
                    self.assertGreater(second["cpu_us"], first["cpu_us"])
                    self.assertEqual(vm.read("token"), "base")
            finally:
                vm.delete(name)

    @unittest.skipUnless((ROOT / "build/vmlinux-smp").exists(), "make smp")
    def test_busy_cores(self):
        with Box(cpus=4, memory=128) as vm:
            before = vm.metrics()
            vm.checked("exec", cmd="for i in 1 2 3 4; do (yes | head -c 1000000 | wc -c) & done; wait")
            after = vm.metrics()
            self.assertGreater(after["cpu_us"], before["cpu_us"])
            if "mmu" in after:
                mmu = after["mmu"]
                self.assertGreater(mmu["pages_4k"] + mmu["pages_2m"] + mmu["pages_1g"], 0)
            if "vcpu" in after:
                cpu = after["vcpu"]
                for key, value in before["vcpu"].items():
                    self.assertGreaterEqual(cpu[key], value)
                self.assertGreater(cpu["io_exits"], before["vcpu"]["io_exits"])
                self.assertGreaterEqual(cpu["exits"], cpu["io_exits"])

    @unittest.skipUnless((ROOT / "build/systems/alpine.ext4").exists(), "make systems")
    def test_system_console(self):
        disk = Volume.import_raw("metrics-" + uuid4().hex, ROOT / "build/systems/alpine.ext4")
        try:
            with System(disk, memory=128, kernel=None) as vm:
                vm.expect(b"bb# ", timeout_ms=30000)
                before = vm.metrics()
                self.assertTrue(vm.shell("printf hello")["ok"])
                after = vm.metrics()
                self.assertGreater(after["cpu_us"], before["cpu_us"])
                if "vcpu" in after:
                    self.assertGreater(after["vcpu"]["exits"], before["vcpu"]["exits"])
        finally:
            disk.delete()


class AsyncMetrics(unittest.IsolatedAsyncioTestCase):
    async def test_counters(self):
        async with AsyncBox() as vm:
            first = await vm.metrics()
            self.assertTrue((await vm.exec("true"))["ok"])
            second = await vm.metrics()
            self.assertGreater(second["cpu_us"], first["cpu_us"])
