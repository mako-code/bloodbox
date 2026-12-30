"""Short handoffs, forced stops and ordinary command boundaries under KVM."""
import concurrent.futures
import os
from pathlib import Path
import time
import unittest
import uuid

from bloodbox import Box


def cpu_ticks(pid):
    return sum(map(int, Path(f"/proc/{pid}/stat").read_text().split()[13:15]))


class Burst(unittest.TestCase):
    def test_select_profile(self):
        for value in (True, -1, 0.1, 129, "10", None):
            with self.assertRaises(ValueError):
                Box(burst_us=value, transport="shared")
        for conflict in [dict(transport="pipe"), dict(cpus=2), dict(kernel="ubuntu"), dict(volume="scratch")]:
            with self.assertRaises(ValueError):
                Box(burst_us=10, **conflict)
        with Box(transport="shared") as vm:
            self.assertEqual(vm.info()["burst_us"], 0)
        with Box(burst_us=64, transport="shared") as vm:
            self.assertEqual(vm.info()["burst_us"], 64)
            for task in Path(f"/proc/{vm.process.pid}/task").iterdir():
                status = (task/"status").read_text()
                self.assertIn("Seccomp:\t2", status)
                self.assertIn("NoNewPrivs:\t1", status)

    def test_gaps_and_idle(self):
        for duration in (1, 48, 128):
            with self.subTest(us=duration), Box(transport="shared", burst_us=duration) as vm:
                vm.exec("true")
                for i in range(600):
                    data = f"{i}:\x00🚀"
                    vm.write("token", data)
                    if i % 23 == 0:
                        deadline = time.perf_counter_ns() + 1000*((duration+i%11)-5)
                        while time.perf_counter_ns() < deadline:
                            pass
                    self.assertEqual(vm.read("token"), data)
                    self.assertTrue(vm.call("ping")["ok"])
                # The client is still open. No info or metrics barrier.
                time.sleep(.025)
                before = cpu_ticks(vm.process.pid)
                time.sleep(.100)
                self.assertEqual(cpu_ticks(vm.process.pid), before)
                self.assertEqual(vm.read("token"), data)
                self.assertGreater(vm.info()["suspended_us"], 70000)

    def test_private_and_named_state(self):
        name = "burst-" + uuid.uuid4().hex
        with Box("ubuntu", transport="shared", burst_us=80) as vm:
            vm.write("token", "a")
            vm.mark()
            vm.write("token", "b")
            self.assertEqual(vm.read("token"), "b")
            vm.rewind()
            self.assertEqual(vm.read("token"), "a")
            vm.unmark()
            for storage in ("file", "memory"):
                vm.write("token", storage)
                with vm.template(storage=storage) as seed, seed.branch() as copy:
                    self.assertEqual(copy.info()["burst_us"], 80)
                    self.assertEqual(copy.read("token"), storage)
                    copy.write("token", "new")
                    self.assertEqual(vm.read("token"), storage)
                    copy.rewind()
                    self.assertEqual(copy.read("token"), storage)
            vm.write("token", "first")
            vm.snapshot(name)
            try:
                vm.write("token", "changed")
                vm.restore(name)
                self.assertEqual(vm.read("token"), "first")
                self.assertEqual(vm.exec("cat token")["stdout"], "first")
                with Box("ubuntu", snapshot=name, transport="pipe") as another:
                    self.assertEqual(another.info()["burst_us"], 0)
                    self.assertEqual(another.read("token"), "first")
            finally:
                vm.delete(name)

    def test_other_channels_and_errors(self):
        with Box(transport="shared", burst_us=80) as vm:
            vm.write("token", "a")
            self.assertFalse(vm.call("read", path="../token")["ok"])
            self.assertFalse(vm.call("write", path="token/x", data="b")["ok"])
            self.assertFalse(vm.call("read", path="token", limit=0)["ok"])
            vm.pause()
            self.assertFalse(vm.call("read", path="token")["ok"])
            vm.resume()
            self.assertEqual(vm.read("token"), "a")
            for length in (0, 3, 4095, 4096, 16350, 16384, 65537, 262144):
                data = os.urandom(length)
                vm.write("file", data)
                self.assertEqual(vm.read("file", binary=True), data)
                text = "v"*length
                vm.write("file", text)
                self.assertEqual(vm.read("file"), text)
            self.assertTrue(vm.run_steps([dict(op="read", path="token")])["ok"])
            self.assertEqual(vm.batch([dict(op="read", path="token")])[0]["stdout"], "a")
            requests = [r for i in range(32) for r in (
                dict(op="write", path="token", data=str(i)), dict(op="read", path="token"))]
            replies = vm.batch([*requests, dict(op="exec", cmd="cat token"),
                                dict(op="read", path="token", timeout_ms=150)])
            self.assertEqual([r["stdout"] for r in replies[1:64:2]], list(map(str,range(32))))
            self.assertEqual([r["stdout"] for r in replies[-2:]], ["31", "31"])
            vm.write("token", "a")
            self.assertEqual(vm.read("token"), "a")
            vm.stop()
            self.assertFalse(vm.call("read", path="token")["ok"])
            vm.checked("boot")
            self.assertFalse(vm.call("read", path="token")["ok"])

    def test_live_process_and_queued_callers(self):
        with Box(transport="shared", burst_us=128) as vm, vm.popen("cat") as proc:
            def work(i):
                path = f"caller-{i}"
                for j in range(96):
                    token = f"{j}-{i}"
                    vm.write(path, token)
                    self.assertEqual(vm.read(path), token)
                    if j % 32 == 1:
                        self.assertEqual(vm.exec(["cat",path])["stdout"], token)
                return path
            with concurrent.futures.ThreadPoolExecutor(4) as threads:
                self.assertEqual(len(set(threads.map(work, range(4)))), 4)
            vm.write("barrier", "before")
            failure = vm.run_steps([dict(op="write", path="barrier", data="after"),
                                    dict(op="exec", cmd="exit 2")])
            self.assertTrue(failure["rolled_back"])
            self.assertEqual(vm.read("barrier"), "before")
            self.assertEqual(proc.communicate(b"\x00\x01ok").stdout, b"\x00\x01ok")
