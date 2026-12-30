"""Access hints are optional. Training commands may never change a checkpoint."""
import json
import os
from pathlib import Path
import struct
import unittest
import uuid

from bloodbox import Box, ROOT


def tag():
    return "training-" + uuid.uuid4().hex


def hints(vm):
    return json.loads(vm.checked("info")["stdout"])["hint_pages"]


class TrainedSnapshots(unittest.TestCase):
    def test_ephemeral(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as parent:
                parent.write("x", "initial")
                parent.checked("exec", cmd="cat x")
                with parent.template(warmup="echo noise > x; touch trial; cat x") as seed:
                    self.assertEqual(parent.read("x"), "initial")
                    self.assertFalse(parent.call("read", path="trial")["ok"])
                    parent.write("x", "changed")
                    with seed.branch() as child:
                        self.assertEqual(child.exec("cat x")["stdout"], "initial")
                        self.assertFalse(child.call("read", path="trial")["ok"])
                        self.assertLess(hints(child), 8192)
                        child.write("x", "child")
                        child.rewind()
                        self.assertEqual(child.read("x"), "initial")
                    self.assertEqual(parent.read("x"), "changed")

    def test_disk(self):
        for cpus in ([1, 4] if (ROOT / "build/vmlinux-smp").exists() else [1]):
            with self.subTest(cpus=cpus), Box(cpus=cpus, memory=128) as vm:
                a, b = tag(), tag()
                vm.write("x", "alpha")
                vm.snapshot(a, warmup="rm x; echo x > noise")
                try:
                    vm.restore(a)
                    inherited = hints(vm)
                    self.assertEqual(vm.read("x"), "alpha")
                    self.assertFalse(vm.call("read", path="noise")["ok"])
                    vm.write("x", "beta")
                    method = vm.snapshot(b)["snapshot_method"]
                    vm.restore(b)
                    if method == "backing" and vm.info()["prefetch"] and os.getenv("BLOODBOX_OBSERVE") != "0":
                        self.assertGreater(inherited, 0)
                        self.assertEqual(hints(vm), inherited)
                        self.assertFalse(vm.info()["tuned"])
                    else:
                        self.assertTrue(vm.info()["tuned"] or not hints(vm))
                    self.assertFalse(vm.call("read", path="noise")["ok"])
                    self.assertEqual(vm.read("x"), "beta")
                    vm.restore(a)
                    self.assertEqual(vm.read("x"), "alpha")
                    self.assertTrue(vm.exec("test ! -e noise")["ok"])
                finally:
                    vm.call("delete", name=a)
                    vm.call("delete", name=b)

    def test_no_publication_on_failure(self):
        with Box() as vm:
            name = tag()
            vm.write("token", "intact")
            before = len(os.listdir(f"/proc/{vm.process.pid}/fd"))
            for cmd in ("exit 7", "sleep 20"):
                with self.assertRaisesRegex(RuntimeError, "warmup"):
                    vm.template(warmup=cmd, timeout_ms=100)
                with self.assertRaisesRegex(RuntimeError, "warmup"):
                    vm.snapshot(name, warmup=cmd, timeout_ms=100)
                self.assertFalse(vm.call("restore", name=name)["ok"])
                self.assertEqual(vm.read("token"), "intact")
            self.assertEqual(len(os.listdir(f"/proc/{vm.process.pid}/fd")), before)
            with vm.template() as seed, seed.branch() as child:
                self.assertEqual(child.read("token"), "intact")
            vm.term_open("sleep 5", wait_ms=0)
            with self.assertRaisesRegex(RuntimeError, "warmup"):
                vm.template(warmup=":")
            vm.term_close()
            self.assertEqual(vm.read("token"), "intact")

    def test_ignore_unusable_hint(self):
        # The optional metadata does not determine correctness.
        name = tag()
        with Box() as vm:
            vm.write("x", "hello")
            vm.snapshot(name, warmup="cat x")
            try:
                path = ROOT / f"state/alpine.64.{name}.bb"
                with path.open("r+b") as f:
                    f.seek(262144-32768)
                    self.assertTrue(0 < struct.unpack("<I", f.read(4))[0] < 8192)
                    f.write(struct.pack("<I", 1 << 29))
                vm.restore(name)
                self.assertTrue(vm.info()["tuned"] or not hints(vm))
                self.assertEqual(vm.read("x"), "hello")
            finally:
                vm.call("delete", name=name)

@unittest.skipUnless((ROOT / "build/python.sqfs").exists() and (ROOT / "build/node.sqfs").exists(),
                     "make dev-images")
class CellTraining(unittest.TestCase):
    def test_trial_never_changes_heap(self):
        for image, lang, put, get, fail in [
            ("python", "python", "items=[123]", "print(items[0])", "raise RuntimeError('trial')"),
            ("node", "javascript", "globalThis.items=[123]", "console.log(items[0])", "throw Error('trial')"),
        ]:
            with self.subTest(lang=lang), Box(image, memory=192) as vm:
                command = getattr(vm, lang)
                opts = dict(warmup="items[0]=456; " + get, warmup_op=lang)
                with self.assertRaisesRegex(RuntimeError, "warmup"):
                    vm.template(**opts)
                self.assertTrue(command(put)["ok"])
                with self.assertRaisesRegex(RuntimeError, "warmup"):
                    vm.template(warmup=fail, warmup_op=lang)
                name = tag()
                vm.snapshot(name, **opts)
                try:
                    with vm.template(**opts) as seed, seed.branch() as child:
                        self.assertEqual(getattr(child, lang)(get)["stdout"], "123\n")
                        info = child.info()
                        self.assertGreater(info["setup_us"], 0)
                        if info["prefetch"]:
                            self.assertGreater(info["hint_pages"], 0)
                        self.assertEqual(command(get)["stdout"], "123\n")
                    command("items[0]=0")
                    vm.restore(name)
                    self.assertEqual(command(get)["stdout"], "123\n")
                finally:
                    vm.delete(name)
                for bad in (dict(warmup_op=lang), dict(warmup="exit", warmup_op="other")):
                    with self.assertRaises(ValueError):
                        vm.template(**bad)
