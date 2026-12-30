"""Reusable, bounded and image-specific restore profiles, plus persistence policy."""
from pathlib import Path
import json
import os
import subprocess
import unittest
import uuid

from bloodbox import Box, Profile, ROOT, ToolError


def tag():
    return "perf-" + uuid.uuid4().hex


class Profiles(unittest.TestCase):
    def setUp(self):
        self.name = tag()
        self.image = ROOT / f"build/{self.name}.sqfs"
        os.link(ROOT / "build/alpine.sqfs", self.image)
        self.addCleanup(self.image.unlink, missing_ok=True)
        self.profile = Profile(self.name)
        self.cache = ROOT/"state"/self.profile.filename
        self.addCleanup(self.cache.unlink, missing_ok=True)

    def test_reuse(self):
        with Box(self.name) as origin:
            origin.checked("exec", cmd="printf immutable >base")
            with origin.template() as template:
                with template.branch() as vm:
                    self.assertFalse(vm.info()["tuned"])
                meta = self.profile.tune("echo discarded >noise; echo change >base")
                self.assertLessEqual(meta["bytes"], 32768 + 256)
                self.assertTrue(0 < meta["hint_pages"] < 8192)
                with template.branch() as vm:
                    info = vm.info()
                    if info["hint_pages"]:
                        self.assertTrue(info["tuned"])
                        self.assertEqual(info["hint_pages"], meta["hint_pages"])
                    self.assertEqual(vm.read("base"), "immutable")
                    self.assertFalse(vm.call("read", path="noise")["ok"])
                with origin.template(warmup=":") as embedded, embedded.branch() as vm:
                    self.assertFalse(vm.info()["tuned"])
                    self.assertEqual(vm.read("base"), "immutable")
                previous = self.cache.read_bytes()
                with self.assertRaises(ToolError):
                    self.profile.tune("exit 123")
                self.assertEqual(self.cache.read_bytes(), previous)
                for bad in (b"", b"bad", previous[:-4], bytes(224) + previous[224:]):
                    self.cache.write_bytes(bad)
                    with template.branch() as vm:
                        self.assertEqual(vm.info()["hint_pages"], 0)
                        self.assertEqual(vm.read("base"), "immutable")
                self.profile.tune()
                with Box(self.name, prefetch=False) as direct:
                    with direct.template() as other, other.branch() as vm:
                        self.assertEqual(vm.info()["hint_pages"], 0)
                        self.assertTrue(vm.exec("true")["ok"])
                self.profile.delete()
                self.assertFalse(self.cache.exists())

    def test_new_image(self):
        def tune(*args):
            return json.loads(subprocess.check_output([ROOT/"bloodbox", "tune", self.name, *args]))
        self.assertIn("hint_pages", tune())
        self.image.unlink()
        os.link(ROOT / "build/ubuntu.sqfs", self.image)
        with Box(self.name) as vm, vm.template() as snap, snap.branch() as child:
            self.assertEqual(child.info()["hint_pages"], 0)
            child.checked("exec", cmd="test -e /etc/debian_version")
        self.assertEqual(tune("--clear"), {"deleted": self.profile.filename})

    def test_sync_policy(self):
        name = tag()
        with Box(self.name) as vm:
            vm.write("x", b"before")
            try:
                self.assertTrue(vm.checked("snapshot", name=name)["durable"])
                vm.delete(name)
                self.assertFalse(vm.park(name, durable=False)["durable"])
                self.assertEqual(vm.info()["state"], "stopped")
                vm.restore(name)
                self.assertEqual(vm.read("x"), "before")
                vm.write("x", b"after")
                with self.assertRaises(ToolError):
                    vm.snapshot(name, durable=False)
                vm.rewind()
                self.assertEqual(vm.read("x"), "before")
            finally:
                vm.call("delete", name=name)


if __name__ == "__main__":
    unittest.main()
