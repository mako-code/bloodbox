"""Both Linux control paths, including blocking wakeups and inherited FDs."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bloodbox import Box, ROOT, _wait_controller


@unittest.skipUnless(sys.platform == "linux", "Linux control transports")
class Channel(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "pidfd_open"), "Linux pidfd exit notification")
    def test_controller_wait_timeout_and_fallback(self):
        before = len(os.listdir("/proc/self/fd"))
        # Keep the first ctypes/libffi load out of the descriptor count.
        with Box(transport="pipe") as vm:
            vm.checked("ping")
            with self.assertRaises(subprocess.TimeoutExpired):
                _wait_controller(vm.process, 3)
            vm.checked("ping")
            with patch.object(os, "pidfd_open", side_effect=OSError("unavailable")):
                vm.close()
            self.assertEqual(vm.process.returncode, 0)
            _wait_controller(vm.process, 1)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_grouped_commands_and_multiple_reply_windows(self):
        with Box(transport="shared") as vm:
            data = "\0" * 262144
            vm.put("nul", data.encode())
            vm.write("a", "initial")
            # Escaping the NULs expands the replies beyond two complete
            # windows. A following mutation must execute exactly once.
            calls = [dict(op="read", path="nul", limit=len(data)) for _ in range(13)]
            calls += [dict(op="exec", cmd="printf updated >>a"), dict(op="read", path="a")]
            responses = vm.batch(calls)
            self.assertEqual(len(responses), len(calls))
            for r in responses[:13]:
                self.assertEqual(r["stdout"], data)
            self.assertTrue(responses[-2]["ok"])
            self.assertEqual(responses[-1]["stdout"], "initialupdated")
            self.assertEqual(vm.read("a"), "initialupdated")

    def test_group_boundaries_and_errors(self):
        with Box(transport="shared") as vm:
            calls = []
            for i in range(131):
                payload = str(i) + "\n🍎" * (3200 if i % 2 else 1)
                calls.extend([dict(op="write", path="f", data=payload),
                              dict(op="read", path="f", limit=262144)])
            calls.insert(128, dict(op="write", path="x", data="x" * (1 << 20)))
            calls.insert(129, dict(op="read", path="absent"))
            replies = vm.batch(calls, atomic=True)
            self.assertEqual(len(calls), len(replies))
            self.assertEqual([i for i, r in enumerate(replies) if not r["ok"]], [128, 129])
            self.assertIn("1 MiB", replies[128]["error"])
            for i, request in enumerate(calls):
                if request["op"] == "write" and i != 128:
                    self.assertEqual(replies[i+1]["stdout"], request["data"])
            self.assertFalse(vm.call("read", path="f")["ok"])
            vm.checked("ping")

    def test_roundtrip(self):
        for mode in ("pipe", "shared"):
            with self.subTest(mode=mode), Box(transport=mode) as box:
                self.assertEqual(box.transport, mode)
                for n in (1, 4095, 4096, 4097, 8192, 262144):
                    data = ("x\0z\n" * ((n + 3)//4))[:n]
                    box.write("text", data)
                    self.assertEqual(box.read("text"), data)
                data = os.urandom(262144)
                box.write("raw", data)
                self.assertEqual(box.read("raw", binary=True), data)
                response = box.exec("head -c 262144 /dev/zero; head -c 262144 /dev/zero >&2", limit=262144)
                self.assertEqual(response["stdout"], "\0" * 262144)
                self.assertEqual(response["stderr"], "\0" * 262144)
                large = box.call("write", data="x" * (1 << 20), path="raw")
                self.assertFalse(large["ok"])
                self.assertIn("1 MiB", large["error"])
                self.assertFalse(box.call("not_a_tool")["ok"])
                self.assertEqual(box.get("raw"), data)
                with box.template() as seed, seed.branch() as branch:
                    self.assertEqual(branch.transport, mode)
                    self.assertEqual(branch.get("raw"), data)
                    self.assertEqual(branch.read("text"), ("x\0z\n" * 65536))
                    branch.checked("ping")

    def test_serializes_callers_and_cleanup(self):
        import sdk.channel  # initialize the process-wide libffi runtime before counting
        initial = len(os.listdir("/proc/self/fd"))
        for mode in ("pipe", "shared"):
            with self.subTest(mode=mode), Box(transport=mode) as box:
                def check(i):
                    name = f"result-{i}"
                    blob = (str(i) + "🍎").encode() * 200
                    box.put(name, blob)
                    self.assertEqual(box.read(name, binary=True), blob)
                    self.assertEqual(box.get(name), blob)
                    answers = box.batch([{"op": "read", "path": name}, {"op": "ping"}])
                    self.assertEqual(answers[0]["stdout"].encode(), blob)
                    self.assertTrue(answers[1]["ok"])
                with ThreadPoolExecutor(max_workers=8) as workers:
                    list(workers.map(check, range(80)))
                # Let the bounded polling window expire. A sleeping VMM
                # should use no CPU between calls.
                status = Path(f"/proc/{box.process.pid}/stat")
                time.sleep(0.05)
                start = status.read_text().split()[13:15]
                time.sleep(0.1)
                self.assertEqual(status.read_text().split()[13:15], start)
                box.checked("ping")
            self.assertEqual(box.process.returncode, 0)
            box.close()
        self.assertEqual(len(os.listdir("/proc/self/fd")), initial)

    def test_peer_exit(self):
        with Box(transport="shared") as box:
            box.checked("ping")
            box.process.kill()
            box.process.wait(timeout=5)
            with self.assertRaises(RuntimeError):
                box.call("info")
        with Box(transport="shared") as box:
            box.checked("ping")
            box.process.stdin.close()
            self.assertEqual(box.process.wait(timeout=5), 0)

    def test_close_inherited(self):
        with tempfile.TemporaryFile(dir=ROOT / "build") as other:
            file = os.readlink(f"/proc/self/fd/{other.fileno()}")
            with subprocess.Popen([ROOT / "build/bloodbox", "serve", "alpine"], cwd=ROOT,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  pass_fds=(other.fileno(),), env={}) as proc:
                proc.stdin.write(b'{"op":"ping"}\n')
                proc.stdin.flush()
                self.assertTrue(json.loads(proc.stdout.readline())["ok"])
                links = {os.readlink(fd) for fd in Path(f"/proc/{proc.pid}/fd").iterdir()}
                self.assertNotIn(file, links)
                self.assertIn("/dev/kvm", links)
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=5), 0)
