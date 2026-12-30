"""Byte-exact controller transfers, atomic delivery and ordered tool pipelines."""
import os
import unittest

from bloodbox import Box


class Transfers(unittest.TestCase):
    def test_share_artifact_across_guests(self):
        before = len(os.listdir("/proc/self/fd"))
        with Box("alpine",transport="shared") as source, Box("ubuntu",transport="pipe") as target:
            data = os.urandom((3<<20)+9)
            source.put("data",data)
            with source.open_artifact("data") as file:
                file.seek(937)
                source.close()
                with self.assertRaisesRegex(ValueError,"max_bytes"):
                    target.put_artifact("out",file,max_bytes=len(data)-1)
                with self.assertRaises(RuntimeError):
                    target.put_artifact("../bad",file)
                self.assertEqual(target.put_artifact("out",file)["size_bytes"],len(data))
                self.assertEqual(file.tell(),937)
                self.assertEqual(target.get("out"),data)
                self.assertEqual(file.read(10),data[937:947])
            with self.assertRaises(ValueError):
                target.put_artifact("out",file)
            with self.assertRaises(TypeError):
                target.put_artifact("out",b"bytes")
            with open(__file__,"rb") as ordinary:
                with self.assertRaisesRegex(ValueError,"sealed"):
                    target.put_artifact("out",ordinary)
            with os.fdopen(os.memfd_create("unsealed",os.MFD_ALLOW_SEALING),"wb") as normal:
                os.fchmod(normal.fileno(),0o600)
                with self.assertRaisesRegex(ValueError,"sealed"):
                    target.put_artifact("out",normal)
            self.assertEqual(target.get("out"),data)
            target.put("empty","")
            with target.open_artifact("empty") as empty:
                self.assertEqual(target.put_artifact("out",empty)["size_bytes"],0)
            self.assertEqual(target.get("out"),b"")
        self.assertEqual(len(os.listdir("/proc/self/fd")),before)

    def test_roundtrip(self):
        before = len(os.listdir("/proc/self/fd"))
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                for size in (0, 1, 262143, 262144, 262145, 524288, 3 * 1024 * 1024 + 5):
                    payload = os.urandom(size)
                    self.assertEqual(box.put("artifact", payload)["size_bytes"], size)
                    self.assertEqual(box.get("artifact", max_bytes=max(1, size)), payload)
                handle = box.open_artifact("artifact")
                with self.assertRaises(PermissionError):
                    os.pwrite(handle.fileno(), b"X", 0)
                box.put("artifact", "new")
                with self.assertRaisesRegex(RuntimeError, "exceeds max_bytes"):
                    box.get("artifact", max_bytes=2)
            with handle:
                self.assertEqual(handle.read(), payload)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_limits_and_atomicity(self):
        with Box() as vm:
            vm.put("x", b"before")
            vm.checked("exec", cmd="chmod 755 x; ln -s x link")
            for path in ["../bad", "link", "missing/dir", "/etc/passwd"]:
                with self.assertRaises(RuntimeError):
                    vm.put(path, b"x" * 262145)
                with self.assertRaises(RuntimeError):
                    vm.get(path)
            vm.checked("pause")
            with self.assertRaises(RuntimeError):
                vm.put("x", b"paused")
            vm.checked("resume")
            with self.assertRaises(RuntimeError):
                vm.put("x", bytes(33 * 1024 * 1024))
            self.assertEqual(vm.get("x"), b"before")
            vm.checked("exec", cmd="test ! -e .bloodbox-write && test -x x")
            vm.put("x", b"after")
            vm.checked("exec", cmd="test -x x")
            with vm.fork() as child:
                self.assertEqual(child.read("x"), "after")

    def test_batch_and_undo(self):
        with Box() as b:
            self.assertEqual(b.batch([]), [])
            misformed = [{"op": "write", "path": "x", "data": "hello"},
                         {"op": "restore", "name": "other"}]
            with self.assertRaises(ValueError):
                b.batch(misformed)
            self.assertFalse(b.call("read", path="x")["ok"])
            attempts = [
                {"op": "write", "path": "x", "data": "hello"},
                {"op": "edit", "path": "x", "old": "wrong", "data": "ok"},
                {"op": "exec", "argv": ["cat", "x"]},
            ]
            replies = b.batch(attempts, atomic=True)
            self.assertEqual([x["ok"] for x in replies], [True, False, True])
            self.assertEqual(replies[2]["stdout"], "hello")
            self.assertFalse(b.call("read", path="x")["ok"])
            attempts[1]["old"] = "hello"
            self.assertTrue(all(x["ok"] for x in b.batch(attempts, atomic=True)))
            self.assertEqual(b.read("x"), "ok")
            # More than a pipe in both directions. Each read is 16 KiB.
            data = "y" * 65536
            calls = [{"op": "write", "path": "y", "data": data},
                     *[{"op": "read", "path": "y"} for _ in range(220)],
                     {"op": "read", "path": "x"}]
            result = b.batch(calls)
            self.assertEqual(len(result), len(calls))
            self.assertTrue(all(x["stdout"] == data[:16384] for x in result[1:-1]))
            self.assertEqual(result[-1]["stdout"], "ok")
