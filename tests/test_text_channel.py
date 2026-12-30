"""The local text shortcut must behave like ordinary JSON, including errors."""
import unittest
from unittest.mock import patch

from bloodbox import Box, ROOT
from sdk.channel import _REQUEST


def untimed(result):
    return {k:v for k,v in result.items() if k != "elapsed_us"}


class TextFrames(unittest.TestCase):
    def compare(self, vm, op, **args):
        vm._rpc.compact_enabled = False
        reference = vm.call(op, **args)
        vm._rpc.compact_enabled = True
        actual = vm.call(op, **args)
        self.assertIn("elapsed_us", actual)
        self.assertEqual(untimed(actual), untimed(reference))

    def test_command_parity(self):
        for kernel in [None] + (["ubuntu"] if (ROOT/"build/kernels/ubuntu/vmlinuz").exists() else []):
            with self.subTest(kernel=kernel), Box(kernel=kernel, transport="shared") as vm:
                self.compare(vm, "ping")
                self.compare(vm, "exec", cmd="printf 'abc'; printf 'xyz' >&2; exit 42")
                self.compare(vm, "exec", cmd="cat", stdin="α\n\0📦\r\n")
                self.compare(vm, "exec", cmd=r"printf '\377\300\351\202'; printf '\201\370' >&2")
                self.compare(vm, "exec", cmd="exit 255")
                self.compare(vm, "exec", cmd="sleep 1", timeout_ms=40)
                self.compare(vm, "exec", cmd="")
                self.compare(vm, "exec", cmd="echo yes\0no")
                for capture in ("head", "head_tail", "tail"):
                    self.compare(vm, "exec", cmd="printf abcdef; printf qwerty >&2",
                                 limit=3, capture=capture)
                self.compare(vm, "write", path="test α", data="abc\0def\nß🐟")
                self.compare(vm, "read", path="test α", offset=4)
                self.compare(vm, "read", path="test α", offset=10, limit=1)
                self.compare(vm, "read", path="test α", offset=(1<<63)-1)
                for path in ("missing", "../outside", "not\0ok", "a//b", ".bloodbox-write", ""):
                    self.compare(vm, "read", path=path)
                self.compare(vm, "shell", source="echo ok; return 7")
                self.compare(vm, "shell", source="printf forked; exit 19", forked=True)
                self.compare(vm, "shell", source="printf firstlast", forked=True,
                             limit=4, capture="head_tail")
                self.compare(vm, "shell", source="exit 0")
                self.compare(vm, "shell", source="echo aaaaaaa", capture="tail", limit=2)
                vm.pause()
                self.compare(vm, "exec", cmd="true")
                vm.resume()
                vm.stop()
                self.compare(vm, "ping")

    def test_only_exact_schemas_are_compacted(self):
        with Box(transport="shared") as vm, patch.object(
                vm._rpc, "_packet", wraps=vm._rpc._packet) as packets:
            def assert_tag(compact, op, **kwargs):
                vm.call(op, **kwargs)
                self.assertEqual(packets.call_args.args[1][0], 3 if compact else ord("{"))
            assert_tag(True, "exec", cmd="false")
            assert_tag(True, "read", path="a", limit=262144, offset=0, base64=False)
            assert_tag(True, "write", path="a", data="1"*16359)
            assert_tag(False, "write", path="b", data="1"*16360)
            assert_tag(False, "write", path="b", data="😀"*8192)
            assert_tag(False, "exec", cmd="echo yes", argv=["false"])
            assert_tag(False, "exec", cmd="test -n \"$O\"", env={"O":"ok"})
            assert_tag(False, "exec", cmd="cat", stdin="eAo=", stdin_base64=True)
            assert_tag(False, "exec", cmd="echo a", base64=True)
            assert_tag(False, "exec", cmd="echo b", capture="invalid")
            assert_tag(True, "shell", source="true", forked=True)
            assert_tag(False, "shell", source="true", forked=1)
            assert_tag(False, "javascript", source="1", forked=True)
            assert_tag(False, "ping", limit=0)
            assert_tag(False, "read", path="a", offset=-1)
            assert_tag(False, "info")
            self.assertEqual(vm.read("a"), "1"*16359)
            self.assertEqual(vm.read("b"), "😀"*8192)

    def test_bad_text_frames_do_not_change_state(self):
        with Box(transport="shared") as vm:
            vm.write("token", "intact")
            for frame in (b"\x03", _REQUEST.pack(3,255,0,1000,50,0,0),
                          _REQUEST.pack(3,3,3,1000,50,0,5)+b"tokenfoo",
                          _REQUEST.pack(3,3,0,1000,50,0,5)+b"token\xff",
                          _REQUEST.pack(3,3,0,1000,50,0,0xffffffff)+b"tokenfoo",
                          _REQUEST.pack(3,2,0,1000,50,0,5)+b"tokenfoo",
                          _REQUEST.pack(3,1,0,0,50,0,9)+b"rm -f tok"):
                r = vm._rpc._send(vm.process, frame, len(frame), 0)
                self.assertFalse(r["ok"], r)
                self.assertEqual(vm.read("token"), "intact")
