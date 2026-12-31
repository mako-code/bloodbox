import json
import subprocess
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Client:
    def __init__(self, *options, image="alpine", tools=None):
        self.process = subprocess.Popen([str(ROOT / "bloodbox"), "mcp", *options, image,
                                         *(["--tools", tools] if tools else [])],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd="/")
        self.replies = {}
        self.arrived = threading.Condition()
        self.next = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            reply = json.loads(line)
            with self.arrived:
                self.replies[reply["id"]] = reply
                self.arrived.notify_all()

    def notify(self, method, **params):
        self.raw(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}))

    def raw(self, line):
        self.process.stdin.write(line.encode() + b"\n")
        self.process.stdin.flush()

    def send(self, method, **params):
        self.next += 1
        self.raw(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params}))
        return self.next

    def wait(self, id, timeout=30):
        with self.arrived:
            if not self.arrived.wait_for(lambda: id in self.replies, timeout):
                raise TimeoutError(id)
            return self.replies.pop(id)

    def start(self, name, **arguments):
        return self.send("tools/call", name=name, arguments=arguments)

    def result(self, id):
        reply = self.wait(id)["result"]
        return dict(json.loads(reply["content"][0]["text"]), failed=reply["isError"])

    def tool(self, name, **arguments):
        return self.result(self.start(name, **arguments))

    def __enter__(self):
        self.wait(self.send("initialize"))
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        self.process.wait(20)
        self.process.stdout.close()


class ForkTools(unittest.TestCase):
    def test_copies_are_independent_and_limited(self):
        with Client("--forks", "3") as c:
            c.tool("write", path="a", data="base")
            c.tool("shell", source="X=kept")
            made = c.tool("fork", count=2)
            self.assertEqual(made["vms"], [1, 2])
            for vm in (1, 2):
                c.tool("write", path="a", data=f"copy {vm}", vm=vm)
            self.assertEqual([c.tool("read", path="a", **a)["stdout"] for a in ({}, {"vm": 1}, {"vm": 2})],
                             ["base", "copy 1", "copy 2"])
            self.assertEqual(c.tool("shell", source='printf %s "$X"', vm=2)["stdout"], "kept")
            # A copy of a copy starts from that copy.
            self.assertEqual(c.tool("fork", vm=2)["vms"], [3])
            self.assertEqual(c.tool("read", path="a", vm=3)["stdout"], "copy 2")
            refused = c.tool("fork")
            self.assertTrue(refused["failed"])
            self.assertIn("at most 3", refused["error"])
            c.tool("close_fork", vm=1)
            self.assertEqual(c.tool("fork")["vms"], [4])  # numbers are never reused
            self.assertEqual(c.tool("forks")["vms"], [0, 2, 3, 4])
            self.assertEqual(c.wait(c.start("read", path="a", vm=1))["error"]["message"], "No VM 1")
            c.tool("adopt_fork", vm=3)
            self.assertEqual(c.tool("read", path="a")["stdout"], "copy 2")
            self.assertEqual(c.tool("forks")["vms"], [0, 2, 4])

    def test_calls_to_different_vms_overlap_and_can_be_cancelled(self):
        with Client("--forks", "2") as c:
            c.tool("fork", count=2)
            start = time.monotonic()
            calls = [c.start("exec", cmd="sleep 1", vm=vm) for vm in (0, 1, 2)]
            self.assertIn("result", c.wait(c.send("ping"), 0.5))
            for id in calls:
                self.assertEqual(c.result(id)["code"], 0)
            self.assertLess(time.monotonic() - start, 2.5)
            slow = c.start("exec", cmd="sleep 60", vm=1)
            queued = c.start("exec", cmd="touch ran", vm=1)
            time.sleep(0.3)
            c.notify("notifications/cancelled", requestId=queued)
            c.notify("notifications/cancelled", requestId=slow)
            start = time.monotonic()
            self.assertEqual(c.tool("exec", cmd="test ! -e ran", vm=1)["code"], 0)
            self.assertLess(time.monotonic() - start, 5)
            # Late cancellations must not disturb the request protocol.
            for _ in range(20):
                id = c.start("exec", cmd="true", vm=1)
                c.notify("notifications/cancelled", requestId=id)
            self.assertEqual(c.tool("exec", cmd="echo ok", vm=1)["stdout"], "ok\n")
            self.assertFalse({slow, queued} & set(c.replies))

    def test_guest_options(self):
        for options in (("--memory", "128"), ("--memory", "128", "--forks", "1")):
            with self.subTest(options=options), Client(*options) as c:
                total = c.tool("exec", cmd="awk '/MemTotal/ {print $2}' /proc/meminfo")["stdout"]
                self.assertGreater(int(total), 96 << 10)
        for command in ("mcp", "serve"):
            refused = subprocess.run([str(ROOT / "bloodbox"), command, "--memry", "128", "alpine"],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            self.assertEqual(refused.returncode, 2)
            self.assertIn(b"invalid option --memry", refused.stderr)

    def test_protocol_and_tool_selection(self):
        with Client("--forks", "1", tools="read,exec") as c:
            names = [tool["name"] for tool in c.wait(c.send("tools/list"))["result"]["tools"]]
            self.assertEqual(names, ["fork", "forks", "adopt_fork", "close_fork", "exec", "read"])
            c.tool("fork")
            self.assertEqual(c.wait(c.start("write", path="a", data="", vm=1))["error"]["message"], "Unknown tool")
        for options in (("--forks", "0"), ("--forks", "65"), ("--forks", "1", "--tools", "bogus")):
            refused = subprocess.run([str(ROOT / "bloodbox"), "mcp", *options[:2], "alpine", *options[2:]],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            self.assertEqual(refused.returncode, 2, options)
        c = Client("--forks", "1")
        self.assertEqual(c.wait(c.send("tools/list"))["error"]["code"], -32002)
        with c:
            catalog = c.wait(c.send("tools/list"))["result"]["tools"]
            names = [tool["name"] for tool in catalog]
            self.assertEqual(len(names), len(set(names)))
            for tool in catalog:
                if tool["name"] != "forks":
                    self.assertIn("vm", tool["inputSchema"]["properties"])
            bad = [("exec", {"cmd": "true", "vm": True}), ("exec", {"cmd": "true", "vm": -1}),
                   ("exec", {"cmd": "true", "other": 1}), ("fork", {"count": 2}), ("fork", {"x": 1}),
                   ("close_fork", {"vm": 0}), ("close_fork", {}), ("nothing", {}), ("model_tools", {})]
            for name, arguments in bad:
                self.assertEqual(c.wait(c.start(name, **arguments))["error"]["code"], -32602, (name, arguments))
            c.raw('{"jsonrpc":"2.0","id":7000,"method":"ping","id":7001}')
            self.assertEqual(c.wait(None)["error"]["code"], -32700)
            c.raw("nonsense")
            self.assertEqual(c.wait(None)["error"]["code"], -32700)
            c.raw(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "x" * (1 << 20)}))
            self.assertEqual(c.wait(None)["error"]["code"], -32600)
            c.tool("mark")
            self.assertTrue(c.tool("rewind", vm=0)["code"] == 0)

    def test_calls_finish_after_input_ends_and_vms_end_with_the_client(self):
        c = Client("--forks", "2").__enter__()
        c.tool("fork", count=2)
        last = c.start("exec", cmd="sleep 0.5; echo done", vm=2)
        c.process.stdin.close()
        self.assertEqual(c.result(last)["stdout"], "done\n")
        self.assertEqual(c.process.wait(10), 0)
        c.process.stdout.close()
        c = Client("--forks", "2").__enter__()
        c.tool("fork", count=2)
        def children():
            path = Path(f"/proc/{c.process.pid}/task/{c.process.pid}/children")
            return [pid for task in path.parent.parent.iterdir() for pid in (task / "children").read_text().split()]
        vms = children()
        self.assertEqual(len(vms), 3)
        c.start("exec", cmd="sleep 60", vm=1)
        time.sleep(0.2)
        c.process.kill()
        c.process.wait()
        deadline = time.monotonic() + 10
        while any(Path(f"/proc/{pid}").exists() for pid in vms):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        c.process.stdin.close()
        c.process.stdout.close()

    @unittest.skipUnless((ROOT / "build/vmlinux-link").exists(), "run make link")
    def test_network_rules_apply_to_copies(self):
        with Client("--forks", "1", "--allow", "example.com") as c:
            c.tool("fork")
            for vm in (0, 1):
                answer = c.tool("exec", cmd="echo $http_proxy; wget -qO- http://denied.invalid/ 2>&1", vm=vm)
                self.assertIn("10.77.0.2:3128", answer["stdout"])
                self.assertIn("403", answer["stdout"])


if __name__ == "__main__":
    unittest.main()
