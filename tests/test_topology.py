"""Larger guests, AP quiescence and sparse checkpoints across the MMIO gap."""
import json
import os
from pathlib import Path
import unittest
import uuid

from bloodbox import Box, ROOT


def tag():
    return "test-" + uuid.uuid4().hex


@unittest.skipUnless((ROOT / "build/vmlinux-smp").exists(), "run make smp for multiple vCPUs")
class MulticoreTests(unittest.TestCase):
    def test_guest_and_worker_state(self):
        for image, cpus in (("alpine", 2), ("ubuntu", 4), ("alpine", 8)):
            name = tag()
            with self.subTest(image=image, cpus=cpus), Box(image, memory=128, cpus=cpus) as vm:
                self.assertEqual(vm.checked("exec", cmd="nproc")["stdout"].strip(), str(cpus))
                self.assertEqual(json.loads(vm.checked("info")["stdout"])["vcpus"], cpus)
                threads = list(Path(f"/proc/{vm.process.pid}/task").iterdir())
                # Recent KVM versions can also attach housekeeping tasks such
                # as the NX huge-page recovery worker to the same group.
                self.assertEqual(sum((t / "comm").read_text().strip() == "bloodbox"
                                     for t in threads), cpus)
                for thread in threads:
                    status = (thread / "status").read_text()
                    self.assertIn("Seccomp:\t2", status)
                    self.assertIn("NoNewPrivs:\t1", status)

                vm.write("file", "before")
                vm.trim()
                vm.snapshot(name)
                try:
                    vm.mark()
                    for i in range(3):
                        vm.checked("exec", cmd="(echo first > file) & (echo second > other) & wait")
                        self.assertEqual(vm.read("other"), "second\n")
                        vm.rewind()
                        self.assertFalse(vm.call("read", path="other")["ok"])
                        self.assertEqual(vm.read("file"), "before")
                    vm.unmark()
                    with vm.fork() as child:
                        self.assertEqual(child.exec("nproc")["stdout"].strip(), str(cpus))
                        child.write("file", "child")
                        self.assertEqual(vm.read("file"), "before")
                    vm.checked("stop")
                    vm.restore(name)
                    self.assertEqual(vm.read("file"), "before")
                    self.assertTrue(vm.exec("sleep 30", timeout_ms=50)["timed_out"])
                    vm.checked("exec", cmd="test $(nproc) -gt 1")
                finally:
                    vm.call("delete", name=name)

    @unittest.skipUnless((ROOT / "build/python.sqfs").exists(), "optional Python image")
    def test_cpu_affinity(self):
        with Box("python", cpus=4, memory=256) as vm:
            # Exercise each CPU explicitly, including non-bootstrap CPUs.
            program = """
import os
from multiprocessing import Pool
def where(i):
    os.sched_setaffinity(0, {i})
    return os.sched_getaffinity(0).pop()
with Pool(4) as pool:
    print(*pool.map(where, range(4)))
"""
            result = vm.checked("exec", argv=["python", "-"], stdin=program, timeout_ms=30000)
            self.assertEqual(result["stdout"], "0 1 2 3\n")


class LaunchHints(unittest.TestCase):
    def test_short_call(self):
        with Box(page_policy="small") as vm:
            self.assertEqual(vm.checked("exec", cmd="printf ok")["stdout"], "ok")
            self.assertEqual(vm.info()["launch_hint_kib"], 0)
            self.assertEqual(vm.info()["launch_hint_us"], 0)

    @unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE") == "1" and
                         (ROOT/"build/node.sqfs").exists(), "make verify")
    def test_first_program_only(self):
        def verify(vm, allowed=False):
            cmd = "node -p 'Buffer.alloc(8388608, 1).length'"
            self.assertEqual(vm.checked("exec", cmd=cmd, timeout_ms=30000)["stdout"], "8388608\n")
            info = vm.info()
            self.assertGreaterEqual(info["launch_hint_kib"], 0)
            self.assertLessEqual(info["launch_hint_kib"], 128 * 1024 if allowed else 0)
            self.assertGreaterEqual(info["launch_hint_us"], 0)
            if not allowed:
                self.assertEqual(info["launch_hint_us"], 0)
            self.assertEqual(vm.checked("exec", cmd=cmd, timeout_ms=30000)["stdout"], "8388608\n")
            after = vm.info()
            for key in ("launch_hint_us", "launch_hint_kib"):
                self.assertEqual(after[key], info[key])

        with Box("node", memory=256, page_policy="small") as vm:
            verify(vm, allowed=True)
        with Box("node", memory=256, page_policy="small", prefetch=False) as vm:
            verify(vm)
        with Box("node", memory=256, page_policy="small") as vm:
            with vm.template() as seed, seed.branch() as branch:
                verify(branch)
            vm.mark()
            verify(vm)
            vm.rewind()
            vm.unmark()


@unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE") == "1", "opt in to large RAM tests")
class LargerGuests(unittest.TestCase):
    def test_memory_ceiling(self):
        with Box(memory=65536) as vm:
            line = vm.checked("exec", cmd="grep MemTotal /proc/meminfo")["stdout"]
            self.assertGreater(int(line.split()[1]), 60 * 1024 * 1024)

    def test_small_page_boot_and_mmio_boundary(self):
        with Box() as vm:
            if not vm.info()["prefetch"]:
                self.skipTest("KVM prefetch unavailable")
        for n in (3072, 3073, 3120, 65536):
            with self.subTest(mib=n), Box(memory=n, page_policy="small") as vm:
                details = vm.info()
                self.assertEqual(details["page_policy"], "small")
                self.assertGreater(details["hint_us"], 0)
                lines = vm.checked("exec", cmd="grep ^MemTotal /proc/meminfo; grep ^oom_kill /proc/vmstat")
                self.assertGreater(int(lines["stdout"].split()[1]), n * 930)
                self.assertIn("oom_kill 0", lines["stdout"])

    def test_large_rewind(self):
        for cpus in ([1, 4] if (ROOT / "build/vmlinux-smp").exists() else [1]):
            with self.subTest(cpus=cpus), Box(memory=4096, cpus=cpus) as vm:
                def checksum(box):
                    return box.checked("exec", cmd="sha256sum sample")["stdout"]
                name = tag()
                vm.checked("exec", cmd="dd if=/dev/zero of=sample bs=1M count=16 2>/dev/null")
                first = checksum(vm)
                vm.snapshot(name)
                try:
                    vm.restore(name)
                    vm.mark()
                    vm.checked("exec", cmd="dd if=/dev/zero of=sample bs=1M count=32 2>/dev/null")
                    self.assertNotEqual(first, checksum(vm))
                    vm.rewind()
                    self.assertEqual(first, checksum(vm))
                    vm.unmark()
                    vm.checked("exec", cmd="echo different >> sample")
                    with vm.fork() as child:
                        self.assertEqual(checksum(vm), checksum(child))
                        self.assertNotEqual(first, checksum(child))
                    vm.rewind()
                    self.assertEqual(first, checksum(vm))
                finally:
                    vm.call("delete", name=name)
