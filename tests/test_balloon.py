"""Cooperative memory pressure with real Linux Virtio drivers."""
import hashlib
import os
import time
import unittest
import uuid

from bloodbox import AsyncBox, Box, ROOT, System, ToolError, Volume


def key():
    return "bl-" + uuid.uuid4().hex


def system_wait(vm, amount):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = vm.info()["balloon"]
        if status["actual_pages"] == amount * 256:
            return status
        vm.console(wait_ms=25)
    raise TimeoutError(vm.info())


stock = (ROOT / "build/kernels/ubuntu/initrd").is_file()
systems = (ROOT / "build/systems/alpine.ext4").is_file() and (ROOT / "build/vmlinux-system").is_file()


class Pressure(unittest.TestCase):
    @unittest.skipUnless(stock, "make compat")
    def test_page_reporting_is_separate_from_explicit_pressure(self):
        for options in (dict(page_reporting=False), dict(kernel="ubuntu", page_reporting=1)):
            with self.assertRaises(ValueError):
                Box(**options)
        name = key()
        with Box(kernel="ubuntu", page_reporting=False) as vm:
            status = vm.info()["balloon"]
            self.assertTrue(status["available"])
            self.assertFalse(status["reporting"])
            self.assertEqual(vm.balloon(8, wait_ms=15000)["actual_pages"], 8*256)
            with vm.fork() as branch:
                self.assertFalse(branch.info()["balloon"]["reporting"])
                self.assertFalse(branch.balloon(0, wait_ms=15000)["reporting"])
                branch.rewind()
                self.assertEqual(branch.info()["balloon"]["actual_pages"], 8*256)
            vm.snapshot(name)
            try:
                with Box(kernel="ubuntu", snapshot=name, page_reporting=True) as restored:
                    self.assertFalse(restored.info()["balloon"]["reporting"])
                    self.assertEqual(restored.balloon(0, wait_ms=15000)["actual_pages"], 0)
                    restored.stop()
                    restored.boot()
                    self.assertTrue(restored.info()["balloon"]["reporting"])
            finally:
                vm.delete(name)

    @unittest.skipUnless(stock and os.environ.get("BLOODBOX_TEST_LARGE") == "1", "make verify")
    def test_large_vms_default_to_explicit_reporting(self):
        for memory, setting, reports in ((8192, None, True), (8193, None, False), (9216, True, True)):
            with self.subTest(memory=memory), Box(kernel="ubuntu", cpus=2, memory=memory,
                                                  page_reporting=setting) as vm:
                self.assertEqual(vm.info()["balloon"]["reporting"], reports)
                self.assertEqual(vm.balloon(4, wait_ms=15000)["actual_pages"], 1024)
                vm.checked("ping")

    def test_device_is_optional(self):
        with Box() as vm:
            self.assertNotIn("balloon", vm.info())
            for value in (True, -1, 0.1, 65):
                with self.assertRaises(ValueError):
                    vm.balloon(value)
            with self.assertRaises(ToolError):
                vm.balloon(1)
            vm.checked("ping")

    @unittest.skipUnless(stock, "make compat")
    def test_active_request_and_nested_restore(self):
        with Box(memory=384, kernel="ubuntu", cpus=4) as vm:
            self.assertTrue(vm.info()["balloon"]["reporting"])
            self.assertFalse(vm.call("balloon")["ok"])
            with self.assertRaisesRegex(ToolError, "256 MiB"):
                vm.balloon(129)
            vm.pause()
            with self.assertRaises(ToolError):
                vm.balloon(0)
            vm.resume()
            data = bytes(range(243)) * 94681
            checksum = hashlib.sha256(data).hexdigest()
            vm.put("original", data)
            start = vm.balloon(48)
            self.assertEqual(start["target_pages"], 48*256)
            self.assertEqual(start["actual_pages"], 0)
            # Save with a configuration change IRQ pending. A branch must
            # deliver it even if no new balloon request is issued.
            with vm.template() as seed, seed.branch() as child:
                for guest in (vm, child):
                    deadline = time.monotonic()+15
                    while guest.info()["balloon"]["actual_pages"] < 48*256 and time.monotonic() < deadline:
                        guest.advance(25)
                    self.assertEqual(guest.info()["balloon"]["actual_pages"], 48*256)
                    guest.mark()
                    self.assertEqual(guest.balloon(0, wait_ms=15000)["actual_pages"], 0)
                    guest.write("original", "different")
                    with self.assertRaisesRegex(ToolError, "unmark"):
                        guest.trim()
                    guest.rewind()
                    self.assertEqual(guest.info()["balloon"]["actual_pages"], 48*256)
                    self.assertEqual(hashlib.sha256(guest.get("original")).hexdigest(), checksum)
                    guest.unmark()
                child.balloon(0, wait_ms=15000)
                self.assertEqual(vm.info()["balloon"]["actual_pages"], 48*256)
            self.assertGreaterEqual(vm.info()["balloon"]["advised_pages"], 48*256)
            vm.balloon(0, wait_ms=15000)
            self.assertEqual(vm.get("original"), data)

    @unittest.skipUnless(stock, "make compat")
    def test_memory_reporting_trim_and_durable_save(self):
        with Box(kernel="ubuntu", memory=512) as vm:
            vm.checked("exec", cmd="dd if=/dev/urandom of=keep bs=1M count=11")
            data = vm.get("keep")
            vm.checked("exec", cmd="dd if=/dev/zero of=unused bs=1M count=32")
            self.assertGreater(vm.trim()["discarded_zero_kib"], 0)
            self.assertEqual(vm.get("unused"), bytes(32 << 20))
            vm.checked("exec", cmd="rm unused")
            for _ in range(8):
                vm.advance(500)
                if vm.info()["balloon"]["reported_pages"]:
                    break
            self.assertGreater(vm.info()["balloon"]["reported_pages"], 0)
            tag = key()
            vm.balloon(32, wait_ms=10000)
            vm.snapshot(tag)
            try:
                vm.balloon(0, wait_ms=10000)
                vm.checked("exec",cmd="rm keep")
                vm.restore(tag)
                self.assertEqual(vm.info()["balloon"]["actual_pages"], 8192)
                vm.balloon(0, wait_ms=10000)
                self.assertEqual(vm.get("keep"), data)
            finally:
                vm.delete(tag)

    @unittest.skipUnless(systems, "make systems")
    def test_whole_system_pressure(self):
        drive = Volume.import_raw(key(), ROOT / "build/systems/alpine.ext4")
        self.addCleanup(drive.delete)
        for kernel in [None] + (["ubuntu"] if stock else []):
            with self.subTest(kernel=kernel), System(drive, cpus=2, kernel=kernel,
                                                   memory=384 if kernel else 128) as vm:
                self.assertFalse(vm.info()["balloon"]["available"])
                vm.expect(b"bb# ", timeout_ms=30000)
                self.assertTrue(vm.info()["balloon"]["available"])
                with self.assertRaises(ValueError):
                    vm.balloon(16, wait_ms=1000)
                vm.balloon(16)
                self.assertEqual(system_wait(vm, 16)["actual_pages"], 4096)
                trim = vm.trim()
                self.assertGreaterEqual(trim["discarded_zero_kib"], 0)
                with vm.fork() as child:
                    self.assertEqual(child.info()["balloon"]["actual_pages"], 4096)
                    child.balloon(0)
                    system_wait(child, 0)
                    self.assertIn("alive", child.shell("echo alive")["stdout"])
                self.assertEqual(vm.info()["balloon"]["actual_pages"], 4096)
                vm.balloon(0)
                system_wait(vm, 0)
                self.assertIn("intact", vm.shell("echo intact")["stdout"])


@unittest.skipUnless(stock, "make compat")
class AsyncPressure(unittest.IsolatedAsyncioTestCase):
    async def test_async_drain_and_restore(self):
        async with AsyncBox(kernel="ubuntu") as vm:
            state = await vm.balloon(8, wait_ms=15000)
            self.assertEqual(state["actual_pages"], 2048)
            self.assertEqual((await vm.balloon(0, wait_ms=15000))["actual_pages"], 0)
