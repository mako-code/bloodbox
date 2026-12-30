"""Interactive Linux PTYs, including snapshots with a waiting process."""
import base64
import json
import sys
import time
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Box


def pump(vm, first, until=None, **options):
    r = first
    data = b""
    deadline = time.monotonic() + 10
    while True:
        if "running" not in r:
            raise AssertionError(r)
        data += base64.b64decode(r["stdout"]) if options.get("base64") else r["stdout"].encode()
        if not r["running"] or (until is not None and until in data):
            return data, r
        if time.monotonic() > deadline:
            raise AssertionError((data[-256:], r))
        r = vm.term_io(wait_ms=100, **options)


class TerminalTests(unittest.TestCase):
    def test_reopen_after_redirecting_all_descriptors(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                script = ("exec 3>&2 </dev/null >/dev/null 2>&1; exec 3>&-; "
                          "sleep .12; echo recovered >/dev/tty; exit 9")
                out, reply = pump(vm, vm.term_open(script, wait_ms=25))
                self.assertEqual((out, reply["code"]), (b"recovered\r\n", 9))
                tty, status = pump(vm, vm.term_open("tty"))
                self.assertEqual(status["code"], 0)
                # Ubuntu's uutils tty may omit the final newline.
                self.assertIn(tty, (b"/dev/pts/0\r\n", b"/dev/pts/0"))

    def test_refuse_old_mac_controller(self):
        with Box() as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_pty_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                for method in (vm.term_open, vm.term_io, vm.term_close):
                    with self.assertRaises(NotImplementedError):
                        method()
                    wire.assert_called_once_with("info", {})
                    wire.reset_mock()

    def test_terminal_state_branches(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as box:
                name = "pty-" + uuid.uuid4().hex
                script = 'stty -echo; printf ready; read -r x; printf %s "$x" >result; printf "ok %s" "$x"'
                self.assertEqual(pump(box, box.term_open(script), b"ready")[0], b"ready")
                self.assertEqual(json.loads(box.checked("info")["stdout"])["state"], "terminal")
                self.assertFalse(box.exec("false")["ok"])
                self.assertFalse(box.call("read_many", paths=["result"])["ok"])
                self.assertFalse(box.term_open()["ok"])
                box.snapshot(name)
                try:
                    box.mark()
                    with box.fork() as child:
                        out, r = pump(child, child.term_io("child\n"))
                        self.assertEqual((out, r["code"]), (b"ok child", 0))
                        self.assertEqual(child.read("result"), "child")
                    self.assertEqual(pump(box, box.term_io("parent\n"))[0], b"ok parent")
                    self.assertEqual(box.read("result"), "parent")
                    box.rewind()
                    self.assertEqual(pump(box, box.term_io("again\n"))[0], b"ok again")
                    box.restore(name)
                    self.assertEqual(pump(box, box.term_io("restored\n"))[0], b"ok restored")
                    self.assertEqual(box.read("result"), "restored")
                finally:
                    box.call("delete", name=name)

    def test_no_loss_at_limit(self):
        with Box() as box:
            r = box.term_open('stty raw; head -c 100003 /dev/zero; exit 7', limit=2048, base64=True)
            data, r = pump(box, r, limit=2048, base64=True)
            self.assertEqual(data, bytes(100003))
            self.assertEqual(r["code"], 7)
            self.assertFalse(r["running"])
            self.assertFalse(box.term_io()["ok"])
            self.assertEqual(box.exec("echo alive")["code"], 0)

    def test_resize_input_and_cleanup(self):
        with Box() as box:
            box.checked("exec", cmd="mkdir d")
            script = 'stty -echo; stty size; read x; stty size; printf "%s,%s,%s" "$PWD" "$FOO" "$x"; sleep 10'
            first = box.term_open(["sh", "-c", script], rows=23, cols=108, env={"FOO": "set"}, cwd="d")
            out, r = pump(box, first, b"23 108")
            self.assertIn(b"23 108", out)
            self.assertTrue(r["running"])
            r = box.term_io(b"data\n", cols=140, rows=42)
            self.assertEqual(r["input_bytes"], 5)
            out, r = pump(box, r, b"/workspace/d,set,data")
            self.assertIn(b"42 140", out)
            if sys.platform == "linux":
                box.checked("pause")
                self.assertFalse(box.term_io()["ok"])
                box.checked("resume")
            self.assertTrue(box.term_io(wait_ms=1)["running"])
            self.assertFalse(box.term_close()["running"])
            self.assertTrue(box.exec("test ! -e /dev/bloodbox")["ok"])
            self.assertFalse(box.term_open(cols=70000)["ok"])
            self.assertFalse(box.term_open(cwd="../")["ok"])
            box.checked("ping")

    def test_ctrl_c_and_output(self):
        with Box() as box:
            cmd = "trap 'echo interrupted; exit 8' INT; printf running; while :; do sleep 2; done"
            pump(box, box.term_open(cmd), b"running")
            out, r = pump(box, box.term_io(b"\x03"))
            self.assertIn(b"interrupted", out)
            self.assertEqual(r["code"], 8)
            box.checked("ping")
