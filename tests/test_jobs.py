"""In-guest services, their output and networking stay inside the VM."""
import base64
import json
import subprocess
import sys
import unittest
import uuid

from bloodbox import Box, ToolError, ROOT

SERVER = ["python3", "-m", "http.server", "8041", "--bind", "127.0.0.1"]
MAC = sys.platform == "darwin"
PYTHON = unittest.skipUnless((ROOT/("macos/build/images/python.img" if MAC else "build/python.sqfs")).exists(),
                             "run make dev-images")


class ServiceTests(unittest.TestCase):
    def test_slots_and_logs(self):
        for cpus in ([1, 4] if MAC or (ROOT/"build/vmlinux-smp").exists() else [1]):
            with self.subTest(cpus=cpus), Box(memory=128, cpus=cpus) as vm:
                with self.assertRaises(ValueError):
                    vm.job(9)
                self.assertFalse(vm.call("job_start", slot=0, cmd="true")["ok"])
                with self.assertRaises(ToolError):
                    vm.start_job(["nonexistent-executable"])
                vm.checked("exec", cmd="mkdir d")
                script = 'cat; printf "%s-%s" "$PWD" "$A"; printf error >&2; exit 23'
                with vm.start_job(["sh","-c",script], env={"A":"7"}, cwd="d", stdin=b"in\0") as job:
                    with self.assertRaises(ToolError):
                        vm.start_job("echo occupied")
                    r = job.wait(base64=True)
                    self.assertEqual((r["running"],r["code"]), (False,23),r)
                    self.assertFalse(r["ok"], r)
                    self.assertEqual(base64.b64decode(r["stdout"]), b"in\0/workspace/d-7")
                    self.assertEqual(base64.b64decode(r["stderr"]), b"error")
                    self.assertEqual(job.poll()["code"], 23)
                    self.assertFalse(job.stop()["ok"])
                with self.assertRaises(ValueError):
                    job.poll()
                jobs = [vm.start_job("sleep 30", slot=n) for n in range(1,9)]
                with self.assertRaises(TimeoutError):
                    jobs[0].wait(timeout_ms=20)
                self.assertTrue(vm.exec("sleep 10 & wait", timeout_ms=100)["timed_out"])
                self.assertTrue(all(j.poll()["running"] for j in jobs))
                for j in jobs:
                    stopped = j.stop()
                    self.assertEqual((stopped["code"], stopped["ok"]), (137, True))
                self.assertTrue(vm.exec("! pidof sleep")["ok"])
                for job in jobs:
                    self.assertIsNone(job.stop())

    def test_job_progress_between_calls(self):
        import time
        with Box() as vm:
            with vm.start_job("sleep .06; printf ready") as job:
                runner = vm.keep_running(slice_ms=8)
                with runner:
                    with self.assertRaises(ValueError), vm.keep_running():
                        pass
                    time.sleep(.25)
                    self.assertEqual(runner.read(), b"")
                with self.assertRaises(ValueError), runner:
                    pass
                result = job.poll()
                self.assertEqual((result["running"], result["stdout"]), (False, "ready"), result)

    def test_bounded_streams(self):
        with Box() as vm:
            with vm.start_job("head -c 2100003 /dev/zero; printf abc; "
                              "head -c 500000 /dev/zero >&2; printf def >&2") as job:
                r = job.wait(base64=True,limit=262144)
                self.assertTrue(r["ok"], r["code"])
                self.assertEqual(base64.b64decode(r["stdout"]), bytes(65533)+b"abc")
                self.assertEqual(base64.b64decode(r["stderr"]), bytes(65533)+b"def")
                self.assertEqual(r["stdout_total_bytes"],2100006)
                self.assertEqual(r["stderr_total_bytes"],500003)
                r = job.poll(limit=2)
                self.assertEqual((r["stdout"], r["stderr"]), ("bc","ef"))
            with vm.start_job("yes") as job:
                r = job.poll(wait_ms=120, limit=17)
                self.assertTrue(r["running"] and r["stdout_truncated"],r)
                last = job.stop(limit=13)
                self.assertEqual(last["stdout_bytes"],13)
                self.assertGreaterEqual(last["stdout_total_bytes"],r["stdout_total_bytes"])

    @PYTHON
    def test_live_http_fork(self):
        name = "http-" + uuid.uuid4().hex
        with Box("python", memory=256, checkpoints=True) as vm:
            vm.write("index.html", "parent")
            with vm.start_job(SERVER,slot=3) as server:
                vm.wait_port(8041)
                self.assertEqual(vm.http(8041).text, "parent")
                self.assertEqual(vm.http(8041,method="HEAD").body, b"")
                self.assertEqual(vm.http(8041, "/absent").status,404)
                self.assertEqual(vm.python("x=41;print(x)")["stdout"], "41\n")
                vm.snapshot(name)
                try:
                    with vm.attempt():
                        vm.write("index.html", "trying")
                        self.assertEqual(vm.http(8041).text,"trying")
                        vm.python("x += 1")
                        with vm.fork() as child:
                            child.write("index.html","child")
                            self.assertEqual(child.http(8041).text,"child")
                            self.assertEqual(child.python("print(x)")["stdout"],"42\n")
                            self.assertTrue(child.job(3).stop()["ok"])
                            with self.assertRaises(TimeoutError):
                                child.wait_port(8041,timeout_ms=100)
                        self.assertEqual(vm.http(8041).text,"trying")
                    self.assertEqual(vm.http(8041).text,"parent")
                    self.assertEqual(vm.python("print(x)")["stdout"],"41\n")
                    vm.job(3).stop()
                    vm.cell_close()
                    vm.restore(name)
                    self.assertEqual(vm.http(8041).text,"parent")
                    self.assertEqual(vm.python("print(x)")["stdout"],"41\n")
                    self.assertIn("GET / HTTP",server.poll()["stderr"])
                    with self.assertRaises(OverflowError):
                        vm.http(8041, max_bytes=32)
                    for args in [dict(path="no"),dict(headers={"connection":"bad"}),
                                 dict(method="GET\nx"),dict(headers={"X-A":"\r\n"})]:
                        with self.assertRaises(ValueError):
                            vm.http(8041,**args)
                finally:
                    vm.delete(name)
            with self.assertRaises(TimeoutError):
                vm.http(8041, timeout_ms=100)
            self.assertTrue(vm.exec("test ! -e /dev/bloodbox")["ok"])

    @PYTHON
    def test_binary_tcp(self):
        echo = """
import socket
s = socket.socket()
s.bind(('127.0.0.1', 5800))
s.listen()
while True:
    c, _ = s.accept()
    with c:
        while data := c.recv(8192):
            c.sendall(data)
"""
        with Box("python",memory=192) as vm, vm.start_job(["python3","-c",echo]):
            vm.wait_port(5800)
            payload = bytes(range(256))*1024
            r = vm.tcp(5800,payload,limit=len(payload),base64=True)
            self.assertTrue(r["ok"],r["stderr"])
            self.assertFalse(r["stdout_truncated"])
            self.assertEqual(base64.b64decode(r["stdout"]),payload)
            self.assertFalse(vm.call("tcp",port=65536)["ok"])
            self.assertFalse(vm.call("wait_port",port=0)["ok"])

    @unittest.skipIf(MAC, "MCP requires Linux")
    def test_mcp(self):
        requests = [dict(method="initialize")]
        for op, args in [("job_start",{"cmd":"echo started","slot":2}),
                         ("job_poll",{"slot":2,"wait_ms":2000}),("job_stop",{"slot":2}),
                         ("job_poll",{"slot":8,"op":"stop"}),("tcp",{"port":12,"host":"bad"})]:
            requests.append(dict(method="tools/call", params={"name": op, "arguments": args}))
        lines = [json.dumps(dict(jsonrpc="2.0",id=i,**r)) for i,r in enumerate(requests)]
        data = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=15,
                              input="\n".join(lines)+"\n",text=True,capture_output=True,check=True)
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        self.assertEqual(len(replies),len(requests))
        def result(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])
        self.assertTrue(result(1)["running"])
        self.assertEqual(result(2)["stdout"],"started\n")
        self.assertFalse(result(3)["running"])
        self.assertEqual(replies[4]["error"]["code"], -32602)
        self.assertEqual(replies[5]["error"]["code"], -32602)
