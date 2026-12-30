#!/usr/bin/env python3
"""Live processes through the shared Python client, which lies next to macos/: python3 tests/sdk_processes.py
The parts of the Linux tests that this backend has, with rewinds and named snapshots instead of forks."""
import asyncio, os, pathlib, sys, unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from bloodbox import AsyncBox, Box, ProcessLimit, ProcessPaused, ProcessTimeout, ToolError

IMAGES = ("alpine", "ubuntu")
READY = "until test -e ready; do sleep 0.01; done"
# A language server in miniature: counts the requests that it has seen, so that lost or repeated state shows.
SERVER = r"""
import json, sys
n = 0
while True:
    size = 0
    while (line := sys.stdin.buffer.readline()) not in (b"\r\n", b""):
        if line.lower().startswith(b"content-length:"): size = int(line.split(b":")[1])
    if not size: break
    m = json.loads(sys.stdin.buffer.read(size)); n += 1
    if m.get("method") == "exit": break
    if "id" in m:
        b = json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"capabilities": {}, "n": n}}).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(b) + b); sys.stdout.buffer.flush()
"""


def each(**options):
    def wrap(f):
        def run(self):
            for image in IMAGES:
                for cpus in (1, 4):
                    with self.subTest(image=image, cpus=cpus), Box(image, cpus=cpus, **options) as vm: f(self, vm)
        return run
    return wrap


class Processes(unittest.TestCase):
    @each()
    def test_streams_limits_and_errors(self, vm):
        self.assertEqual(vm.processes(), [])
        with vm.popen(["sh", "-c", 'printf "%s" "$P"; printf XYZ >&2; cat; exit 29'], env={"P": "λ"}) as p:
            got = p.communicate(b"z\0\n\xff"); self.assertEqual((got.stdout, got.stderr, got.code, got.done), ("λ".encode() + b"z\0\n\xff", b"XYZ", 29, True))
        with vm.popen("printf abc; printf 123 >&2; exit 11") as p:
            with self.assertRaises(ProcessLimit) as e: p.communicate(max_bytes=3)
            a, b = e.exception.partial, p.communicate(max_bytes=3)
            self.assertEqual((a.stdout + b.stdout, a.stderr + b.stderr, b.code, a.output_pending), (b"abc", b"123", 11, True))
        with vm.popen("cat") as p: self.assertEqual(p.communicate("exactly", max_bytes=7).stdout, b"exactly")
        with vm.popen("exec 0<&-; printf closed; sleep 0.1; exit 13") as p:
            self.assertEqual(p.io(wait_ms=2000).stdout, b"closed"); r = p.communicate(b"x" * 300000); self.assertEqual((r.code, r.accepted, r.done), (13, 0, True))
        with vm.popen("printf start; sleep 15") as p:
            with self.assertRaises(ProcessTimeout) as e: p.communicate(timeout_ms=150)
            self.assertEqual((e.exception.partial.stdout, e.exception.partial.running), (b"start", True))
            self.assertEqual(p.kill().code, 137); self.assertTrue(p.communicate(max_bytes=0).done)
        for method, code in (("interrupt", 130), ("terminate", 143)):
            with vm.popen(["sleep", "30"]) as p: getattr(p, method)(); self.assertEqual(p.communicate(timeout_ms=3000).code, code)
        with self.assertRaises(ToolError) as e: vm.popen(["/not/here"])
        self.assertEqual((e.exception.result["code"], e.exception.result["stderr"]), (127, "bloodbox: /not/here: not found\n"))
        with self.assertRaises(ToolError): vm.popen("true", cwd="../root")
        data = bytes(range(256)) * 8192 # 2 MiB
        with vm.popen("tee /dev/stderr") as p: r = p.communicate(data, max_bytes=8 << 20); self.assertTrue(r.stdout == data and r.stderr == data)

    @each()
    def test_slots_and_stale_handles(self, vm):
        a = [vm.popen(["cat"]) for _ in range(8)]; self.assertEqual([p.slot for p in a], list(range(8, 0, -1)))
        with self.assertRaises(ToolError): vm.popen("true")
        for i, p in enumerate(a): self.assertEqual(p.communicate(str(i)).stdout, str(i).encode())
        for p in a:
            p.close(); p.close()
            with self.assertRaises(ToolError): p.io()
        with vm.popen("cat", slot=8) as p: a[0].close(); self.assertEqual(p.communicate("ok").stdout, b"ok")
        self.assertEqual(vm.processes(), []); self.assertTrue(vm.exec("true")["ok"])

    @each()
    def test_commands_do_not_disturb(self, vm):
        with vm.popen("sleep 60 & echo $! > child; cat") as p:
            self.assertFalse(vm.exec("sleep 60 & exit 3")["ok"]); self.assertTrue(vm.exec("sleep 60", timeout_ms=100)["timed_out"])
            vm.write("f", "1"); self.assertEqual(vm.read("f"), "1")
            self.assertEqual(p.io("still", wait_ms=2000).stdout, b"still"); self.assertTrue(vm.exec("kill -0 $(cat child)")["ok"])
            self.assertTrue(p.pause().paused)
            with self.assertRaises(ProcessPaused): p.communicate()
        self.assertFalse(vm.exec("kill -0 $(cat child)")["ok"])

    @each(checkpoints=True)
    def test_checkpoints(self, vm):
        name = f"sdk-proc-{os.getpid()}"
        with vm.popen("printf output; printf error >&2; touch ready; cat") as p:
            vm.checked("exec", cmd=READY); self.assertTrue(p.pause().paused)
            data = bytes(range(256)) * 1024; one = p.io(data, limit=1, shutdown=True); self.assertTrue(0 < one.accepted < len(data) and not one.stdin_closed)
            saved = vm.processes(); vm.snapshot(name)
            def finish(guest, suffix):
                self.assertEqual(guest.processes(), saved)
                with guest.attach_process(p.id) as x:
                    self.assertFalse(x.resume().paused); r = x.communicate(suffix)
                    self.assertTrue(one.stdout + r.stdout == b"output" + data[:one.accepted] + suffix); self.assertEqual((one.stderr + r.stderr, r.code), (b"error", 0))
                with self.assertRaises(ToolError): x.io()
            try:
                with Box(vm.image, snapshot=name, checkpoints=True) as branch: finish(branch, b"branch")
                vm.mark(); finish(vm, b"original"); vm.rewind(); finish(vm, b"rewound"); vm.unmark(); vm.restore(name); finish(vm, b"restored")
                vm.restore(name); r = vm.batch([{"op": "exec_many", "commands": [{"cmd": "kill -9 -1"}, {"cmd": "exit 1"}], "atomic": True}]); self.assertTrue(r[0]["rolled_back"]); finish(vm, b"group")
            finally: vm.delete(name)

    def test_language_server(self):
        with Box("python", checkpoints=True) as vm:
            with vm.lsp(["python3", "-c", SERVER]) as lsp:
                n = lsp.request("count")["n"]; self.assertEqual(lsp.request("count")["n"], n + 1)
                vm.mark(); self.assertEqual(lsp.request("count")["n"], n + 2); vm.exec("exit 1"); vm.exec("sleep 9", timeout_ms=50); self.assertEqual(lsp.request("count")["n"], n + 3)
                vm.rewind(); self.assertEqual(vm.attach_lsp(lsp.id).request("count")["n"], n + 2) # the server is back at the mark


class AsyncProcesses(unittest.IsolatedAsyncioTestCase):
    async def test_async(self):
        for image in IMAGES:
            async with AsyncBox(image, checkpoints=True) as vm:
                async with await vm.popen("cat") as p:
                    self.assertTrue((await p.pause()).paused); await vm.mark(); await p.resume(); self.assertEqual((await p.communicate("a")).stdout, b"a")
                    await vm.rewind(); self.assertTrue((await vm.processes())[0]["paused"]); await vm.unmark(); await p.resume(); self.assertEqual((await p.communicate("b")).stdout, b"b")
                async with await vm.popen("sleep 30") as p:
                    t = asyncio.create_task(p.communicate(timeout_ms=60000)); await asyncio.sleep(.075); t.cancel()
                    with self.assertRaises(asyncio.CancelledError): await t
                    self.assertTrue(vm.closed)


if __name__ == "__main__": unittest.main()
