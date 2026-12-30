"""Public lifecycle helpers and trusted local CLI commands."""
import json
import subprocess
import unittest
import uuid

from bloodbox import Box, ToolError, Snapshot, Volume, ROOT


def tag():
    return "scope_" + uuid.uuid4().hex


def cli(*args, json_result=True):
    done = subprocess.run([ROOT/"bloodbox", *args], cwd=ROOT, timeout=30, check=True,
                          text=True, capture_output=True)
    return json.loads(done.stdout) if json_result else done.stdout


class Lifecycle(unittest.TestCase):
    def test_api(self):
        with Box() as vm:
            name = tag()
            vm.write("x", b"text")
            vm.pause()
            self.assertEqual(vm.info()["state"], "paused")
            vm.resume()
            self.assertEqual(vm.info()["state"], "ready")
            vm.park(name)
            try:
                self.assertEqual(vm.info()["state"], "stopped")
                self.assertIn(Snapshot("alpine", name), vm.snapshots())
                vm.boot()
                with self.assertRaises(ToolError) as caught:
                    vm.read("x")
                self.assertEqual(caught.exception.op, "read")
                self.assertFalse(caught.exception.result["ok"])
                vm.stop()
                vm.restore(name)
                self.assertEqual(vm.read("x"), "text")
            finally:
                vm.delete(name)
            self.assertNotIn(Snapshot("alpine", name), vm.snapshots())

    def test_cli(self):
        a, b = tag(), tag()
        self.assertIn("ubuntu", {d["name"] for d in cli("images")})
        try:
            result = cli("snapshot", "create", "ubuntu", a, "--memory", "96",
                         "--setup", "echo 42 >x", "--warmup", "echo 0 >x")
            self.assertEqual(result["memory"], 96)
            self.assertIn(a, {d["name"] for d in cli("snapshot", "list", "--image", "ubuntu")})
            self.assertTrue(cli("snapshot", "verify", "ubuntu", a)["verified"])
            self.assertEqual(cli("snapshot", "show", "ubuntu", a)["memory"], 96)
            cli("snapshot", "clone", "ubuntu", a, b, "--setup", "echo 43 >x")
            self.assertEqual(cli("snapshot", "run", "ubuntu", a, "cat x", json_result=False), "42\n")
            self.assertEqual(cli("snapshot", "run", "ubuntu", b, "cat x", json_result=False), "43\n")
            for name in (a, b):
                cli("snapshot", "delete", "ubuntu", name)
        finally:
            for s in Snapshot.list("ubuntu"):
                if s.name in (a, b):
                    s.delete()

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "optional data volume")
    def test_disk_cli(self):
        name = tag()
        try:
            cli("volume", "create", name, "--size", "128")
            self.assertEqual(cli("volume", "show", name)["bytes"], 128 << 20)
            self.assertIn(name, [v["name"] for v in cli("volume", "list")])
            cli("volume", "delete", name)
            self.assertNotIn(Volume(name), Volume.list())
        finally:
            if Volume(name) in Volume.list():
                Volume(name).delete()
