"""Compatibility of private group framing with public JSON."""
import unittest
from unittest.mock import patch

from bloodbox import Box
from sdk.channel import _encode_group, _group_result, _GROUP_HEADER, _GROUP_REPLY, _STEP


def untimed(value):
    if isinstance(value, dict):
        return {k: untimed(v) for k, v in value.items() if k not in ("elapsed_us", "rewind_us")}
    if isinstance(value, list):
        return list(map(untimed, value))
    return value


class StepFrames(unittest.TestCase):
    def test_worker_roundtrip_requires_rewind(self):
        data = dict(language="steps", to_mark=True,
                    steps=[dict(op="write", path="stamp", data="hello"), dict(op="read", path="stamp")])
        frame = _encode_group("trial", data)
        with Box(transport="shared") as vm:
            vm.mark()
            vm._rpc.compact_enabled = False
            expected = vm.call("trial", **data)
            vm._rpc.compact_enabled = True
            packet = vm._rpc._packet(vm.process, frame, len(frame), 0)
            self.assertEqual(packet[0], 5)
            self.assertEqual(untimed(expected), untimed(_group_result(packet, frame)))
            self.assertTrue(vm.exec("test ! -e stamp")["ok"])
            for invalid in (packet[:16], b"\4"+packet[1:], packet[:-1], b""):
                with self.assertRaises(RuntimeError):
                    _group_result(invalid, frame)
            with self.assertRaises(RuntimeError):
                _group_result(packet, _encode_group("run_steps", {"steps":data["steps"]}))

    def test_wire_equivalence(self):
        with Box(transport="shared") as vm:
            def compare(op="run_steps", **options):
                vm._rpc.compact_enabled = False
                reference = vm.call(op, **options)
                vm._rpc.compact_enabled = True
                with patch.object(vm._rpc, "_packet", wraps=vm._rpc._packet) as packets:
                    reply = vm.call(op, **options)
                    self.assertEqual(packets.call_args.args[1][0], 4)
                self.assertEqual(untimed(reply), untimed(reference))

            steps = [dict(op="write", path="notes", data="🐟🐟\n\x00🕊"),
                     dict(op="read", path="notes", offset=4),
                     dict(op="exec", cmd="cat; echo msg >&2", stdin="hello\x00🐟"),
                     dict(op="shell", source="export n=5; echo $n"),
                     dict(op="shell", source="n=6; echo $n", forked=True), dict(op="cell_close")]
            compare(steps=steps)
            compare(steps=steps, dry_run=True)
            for mode in ("head", "tail", "head_tail"):
                compare(steps=steps, capture=mode, limit=3)
            compare(steps=[dict(op="exec", cmd=r"printf '\377\376'")])
            compare(steps=[dict(op="read", path="notes", offset=1)])
            compare(steps=[dict(op="read", path="notes")]*128)
            compare(steps=[dict(op="read", path="..")])
            compare(steps=[dict(op="shell", source="a\x00b")])
            compare(steps=[dict(op="read", path="missing"), *steps], stop_on_error=False)
            compare(steps=[dict(op="exec", cmd="sleep 1")], timeout_ms=100)
            compare("exec_many", commands=[dict(cmd="echo yes")]*8)
            compare("exec_many", commands=[dict(cmd="false"), dict(cmd="true")], atomic=False)
            vm.pause()
            compare(steps=steps)
            vm.resume()
            vm.stop()
            compare(steps=steps)

    def test_fallback_is_lossless(self):
        for item in [dict(op="write", path="a"), dict(op="write", path="a", data=None),
                     dict(op="write", path="a", data="X"*131072), dict(op="snapshot"),
                     dict(op="exec", argv=["echo"]), dict(op="exec", cmd="x", env={"A":"1"}),
                     dict(op="exec", cmd="cat", stdin_base64=True),
                     dict(op="read", path="x", offset=True), dict(op="read", path="x", offset=1 << 63),
                     dict(op="shell", source="echo", forked=1), dict(op="javascript", source="1", forked=True),
                     dict(op="cell_close", source="true"), dict(op=[]), None]:
            self.assertIsNone(_encode_group("run_steps", dict(steps=[item])))
        for key, value in (("base64", True), ("dry_run", 1), ("cmd", ""), ("commands", []),
                           ("timeout_ms", 0), ("capture", "invalid"), ("limit", 1 << 32)):
            self.assertIsNone(_encode_group("run_steps", {"steps":[dict(op="cell_close")], key:value}))
        self.assertIsNone(_encode_group("exec_many", dict(commands=[dict(op="write", cmd="true")])))

    def test_bad_lengths_and_flags_do_not_start_first_step(self):
        with Box(transport="shared") as vm:
            vm.write("token", "intact")
            write = dict(op="write", path="token", data="changed")
            first = _encode_group("run_steps", dict(steps=[write], atomic=False))
            two = _encode_group("run_steps", dict(steps=[write, write], atomic=False))
            for frame in [b"\4", first + b"\0", two[:-1], first[:1]+b"\0"+first[2:],
                          first[:3]+b"\x10"+first[4:], first[:2]+b"\3"+first[3:],
                          first[:3]+b"\x08"+first[4:], two[:-1]+b"\xff",
                          *[two[:len(first)] + _STEP.pack(*bad) for bad in [
                              (1, 0xffffffff, 2, 0), (3, 0, 0xffffffff, 0), (10, 0, 0, 0),
                              (4, 0, 0, 1), (2, 0, 0, 1 << 63)]]]:
                reply = vm._rpc._send(vm.process, frame, len(frame), 0)
                self.assertFalse(reply["ok"])
                self.assertNotIn("results", reply)
                self.assertEqual(vm.read("token"), "intact")

    def test_reply_boundaries(self):
        frame = _GROUP_HEADER.pack(4, 1, 0, 0, 1000, 20)
        head = _GROUP_REPLY.pack(4, 20, 1)
        for packet in [b"\4", head, head + _STEP.pack(0, 1, 0, 1),
                       head + _STEP.pack(0, 0, 0, 1) + b"x",
                       head + _STEP.pack(0, 0, 21, 1) + b"x"*21,
                       head + _STEP.pack(3, 0, 0, 1)]:
            with self.assertRaises(RuntimeError):
                _group_result(packet, frame)
