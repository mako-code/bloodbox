"""A running call still notices its client: pings, cancellation and a lost connection."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Client:
    def __init__(self, image="alpine"):
        env = dict(os.environ, BLOODBOX_MEMORY_MIB="64")
        self.process = subprocess.Popen([str(ROOT / "bloodbox"), "mcp", image], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, env=env, cwd=ROOT)
        self.send("initialize", 0)
        assert self.reply()["id"] == 0

    def raw(self, text):
        self.process.stdin.write(text.encode())
        self.process.stdin.flush()

    def send(self, method, key=None, **params):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if key is not None:
            message["id"] = key
        self.raw(json.dumps(message) + "\n")

    def tool(self, key, name, **arguments):
        self.send("tools/call", key, name=name, arguments=arguments)

    def reply(self):
        return json.loads(self.process.stdout.readline())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


def text(reply):
    return json.loads(reply["result"]["content"][0]["text"])


@unittest.skipUnless(sys.platform == "linux", "Linux controller")
class Attention(unittest.TestCase):
    def test_ping_during_a_call(self):
        with Client() as c:
            c.tool(1, "exec", cmd="sleep 3; echo done", timeout_ms=9000)
            time.sleep(0.2)
            start = time.monotonic()
            c.send("ping", "a\"b,}")
            self.assertEqual(c.reply(), {"jsonrpc": "2.0", "id": "a\"b,}", "result": {}})
            self.assertLess(time.monotonic() - start, 2)
            # An ordinary request keeps its place behind the running call.
            c.tool(2, "exec", cmd="echo second")
            c.send("ping", 3)
            self.assertEqual(c.reply()["id"], 3)
            first, second = c.reply(), c.reply()
            self.assertEqual((first["id"], second["id"]), (1, 2))
            self.assertIn("done", text(first)["stdout"])
            self.assertIn("second", text(second)["stdout"])

    def test_cancel_stops_the_command_and_keeps_the_vm(self):
        with Client() as c:
            c.tool(0, "write", path="keep", data="yes")
            self.assertFalse(c.reply()["result"]["isError"])
            for key, name, args in (
                    ("one", "exec", dict(cmd="echo $$ >pid; sleep 60", timeout_ms=100000)),
                    (7, "shell", dict(source="sleep 60", timeout_ms=100000)),
                    (8, "exec_many", dict(commands=[{"cmd": "sleep 30"}, {"cmd": "touch never"}],
                                          timeout_ms=100000)),
                    (9, "wait_port", dict(port=9999, timeout_ms=100000))):
                with self.subTest(tool=name):
                    start = time.monotonic()
                    c.tool(key, name, **args)
                    time.sleep(0.3)
                    # A cancellation for some other request changes nothing.
                    c.send("notifications/cancelled", requestId="other")
                    c.send("notifications/cancelled", requestId=key, reason="{\"id\":1}")
                    # No response follows for the cancelled request.
                    c.tool(100, "exec", cmd="cat keep; test ! -e never && ! pgrep sleep")
                    r = c.reply()
                    self.assertEqual(r["id"], 100)
                    self.assertFalse(r["result"]["isError"], r)
                    self.assertLess(time.monotonic() - start, 8)

    def test_split_and_malformed_frames(self):
        with Client() as c:
            c.tool(1, "exec", cmd="sleep 2")
            for part in ('{"jsonrpc":"2.0","method":"pi', 'ng","id":5}\n{"jsonrpc":"2.0","id":[1],"method":"ping"}\n',
                         "nonsense\n", '{"jsonrpc":"2.0","method":"ping","method":"x","id":6}\n'):
                c.raw(part)
                time.sleep(0.3)
            self.assertEqual(c.reply()["id"], 5)
            self.assertEqual(c.reply()["id"], 1)
            self.assertEqual(c.reply()["error"]["code"], -32600)
            self.assertEqual(c.reply()["error"]["code"], -32700)
            c.reply()
            c.tool(9, "exec", cmd="echo alive")
            self.assertIn("alive", text(c.reply())["stdout"])

    def test_vm_ends_with_its_client(self):
        for transport in ("pipe", "shared"):
            with self.subTest(transport=transport):
                program = ("from bloodbox import Box\n"
                           f"b = Box(transport={transport!r}); b.exec('true'); print(b.process.pid, flush=True)\n"
                           "b.exec('sleep 60', timeout_ms=100000)\n")
                client = subprocess.Popen([sys.executable, "-c", program], cwd=ROOT, stdout=subprocess.PIPE)
                pid = int(client.stdout.readline())
                time.sleep(0.5)
                os.kill(client.pid, signal.SIGKILL)
                client.wait()
                client.stdout.close()
                end = time.monotonic() + 5
                while time.monotonic() < end and Path(f"/proc/{pid}/exe").exists():
                    time.sleep(0.05)
                self.assertFalse(Path(f"/proc/{pid}/exe").exists())

    def test_deadline_is_not_rounded_to_a_tick(self):
        from bloodbox import Box
        with Box() as vm:
            for ms in (120, 600):
                start = time.monotonic()
                self.assertTrue(vm.exec("sleep 9", timeout_ms=ms)["timed_out"])
                self.assertLess(time.monotonic() - start, ms / 1000 + 0.2)


if __name__ == "__main__":
    unittest.main()
