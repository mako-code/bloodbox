"""Checked mixed requests over JSON, binary-safe SDK, and MCP."""
import base64
import json
import os
import subprocess
import sys
import unittest

from bloodbox import Box, AsyncBox, ROOT


def edit(data):
    return [{"op": "write", "path": "src", "data": data},
            {"op": "exec", "cmd": "cat src >out; printf %s \"$ORDER\"",
             "env": {"ORDER": "second"}},
            {"op": "read", "path": "out", "offset": 1}]


class Steps(unittest.TestCase):
    def exercise(self, vm):
        vm.write("src", "before")
        request = edit("BLOOD")
        r = vm.run_steps(request)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["rolled_back"])
        self.assertEqual([x["stdout"] for x in r["results"]], ["", "second", "LOOD"])
        self.assertEqual(vm.read("out"), "BLOOD")
        vm.mark()
        r = vm.run_steps(edit("preview"), dry_run=True)
        self.assertTrue(r["ok"] and r["rolled_back"], r)
        self.assertEqual(r["results"][-1]["stdout"], "review")
        self.assertEqual(vm.read("src"), "BLOOD")
        steps = [*edit("lost"), {"op": "exec", "argv": ["sh", "-c", "echo bad >&2; exit 9"]},
                 {"op": "read", "path": "src"}]
        for stop in (True, False):
            r = vm.run_steps(steps, stop_on_error=stop)
            self.assertTrue(not r["ok"] and r["rolled_back"], r)
            self.assertEqual((r["code"], len(r["results"])), (9, 4 if stop else 5))
            self.assertEqual(r["results"][3]["stderr"], "bad\n")
            if not stop:
                self.assertEqual(r["results"][4]["stdout"], "lost")
            self.assertEqual(vm.read("out"), "BLOOD")
        r = vm.run_steps(steps, atomic=False)
        self.assertFalse(r["rolled_back"])
        self.assertEqual(vm.read("out"), "lost")
        vm.rewind()
        vm.unmark()
        self.assertEqual(vm.read("out"), "BLOOD")

    def test_interleaved(self):
        mac = sys.platform == "darwin"
        smp = mac or (ROOT/"build/vmlinux-smp").is_file()
        runs = [("alpine", 1, "pipe" if mac else "shared"), ("ubuntu", 4 if smp else 1, "pipe")]
        for image, cpus, transport in runs:
            with self.subTest(image=image, cpus=cpus), Box(
                    image, cpus=cpus, transport=transport, checkpoints=True) as vm:
                self.exercise(vm)

    @unittest.skipUnless((ROOT/"build/kernels/ubuntu/initrd").is_file(), "make compat")
    def test_distribution_kernel(self):
        with Box("ubuntu", memory=512, kernel="ubuntu") as vm:
            self.exercise(vm)

    def test_binary_and_limits(self):
        with Box() as vm:
            blob = bytes(range(256))*125
            steps = [{"op":"write", "path":"a", "data":blob},
                     {"op":"read", "path":"a", "offset":3},
                     {"op":"exec", "argv":["cat"], "stdin":blob}]
            r = vm.run_steps(steps, limit=7, capture="head_tail", base64=True)
            self.assertTrue(r["ok"], r)
            self.assertIs(steps[0]["data"], blob)
            self.assertIs(steps[2]["stdin"], blob)
            _, file, cmd = r["results"]
            self.assertEqual(base64.b64decode(file["stdout"]), blob[3:10])
            self.assertTrue(file["stdout_truncated"])
            self.assertNotIn("stdout_split", file)
            self.assertEqual(file["stdout_total_bytes"], len(blob)-3)
            self.assertEqual(base64.b64decode(cmd["stdout"]), blob[:3]+blob[-4:])
            self.assertEqual(cmd["stdout_split"], 3)
            self.assertEqual(vm.read("a", binary=True), blob)
            r = vm.run_steps([steps[1]]*128, base64=True)
            self.assertTrue(r["ok"], r.get("error"))
            self.assertEqual(r["stream_limit"], 2008)
            self.assertEqual(len(r["results"]), 128)
            self.assertTrue(all(base64.b64decode(x["stdout"]) == blob[3:2011] for x in r["results"]))
            r = vm.run_steps([{"op":"write", "path":"empty", "data":b""},
                              {"op":"read", "path":"empty"}, {"op":"read","path":"a","offset":len(blob)}])
            self.assertTrue(r["ok"] and all(not x["stdout_truncated"] for x in r["results"]))

    def test_before_mutation(self):
        with Box() as vm:
            writes = [dict(op="write", path="x", data="fail")]
            for invalid in [dict(op="read", path="../a"), dict(op="write",path="a"),
                            dict(op="write",path="a\0b",data=""), dict(op="read",path="x",offset=1 << 63),
                            dict(op="write",path="a",base64=True,data="%%%"),dict(op="shell",source="a\0b"),
                            dict(op="exec",cmd="touch b", argv=["echo"]),dict(op="javascript",source="1",forked=True),
                            dict(op="exec",cmd="true",env={"A=B":"bad"}),dict(op="read",path="a",cmd="echo"),
                            dict(op="exec",argv=["cat"],stdin="%%",stdin_base64=True),
                            dict(op="write",path="y",data="a"*262144),
                            dict(op="snapshot"),dict(op="run_steps"),dict(op="term_open")]:
                r = vm.call("run_steps", steps=[*writes,invalid],atomic=False)
                self.assertFalse(r["ok"], str(invalid)[:60])
                self.assertNotIn("results", r)
            for invalid in [[], ["true"], writes*129, [dict(op="exec",cmd="echo",timeout_ms=3)],
                            [dict(op="exec",cmd="a",argv=["b"])], [dict(op="read",path="x",cpt=True)]]:
                with self.assertRaises(ValueError):
                    vm.run_steps(invalid)
            with self.assertRaises(ValueError):
                vm.run_steps(writes, atomic=False,dry_run=True)
            self.assertTrue(vm.exec("test ! -e x")["ok"])

    def test_timeout_and_pipes(self):
        with Box() as vm, vm.popen("printf started; touch ready; cat") as p:
            vm.checked("exec", cmd="until test -e ready; do sleep .01; done")
            result = vm.run_steps([dict(op="write",path="x",data="changed"),
                                   dict(op="exec",cmd="printf here; sleep 6"),
                                   dict(op="exec",cmd="touch y")], timeout_ms=200,stop_on_error=False)
            self.assertTrue(result["timed_out"] and result["rolled_back"], result)
            self.assertEqual((result["code"],len(result["results"])), (124,2))
            self.assertEqual(result["results"][-1]["stdout"],"here")
            self.assertEqual(p.communicate(b"\x00").stdout,b"started\x00")
            self.assertTrue(vm.exec("test ! -e x && test ! -e y")["ok"])

    def test_interpreter_rollback(self):
        for image, op, init, code, show in [
            ("alpine","shell","n=7","n=9; echo $n","echo $n"),
            ("python","python","n=7","n=9; print(n)","print(n)"),
            ("node","javascript","globalThis.n=7","n=9; console.log(n)","console.log(n)")]:
            if image != "alpine":
                if sys.platform == "darwin" and os.environ.get("BLOODBOX_TEST_LARGE") != "1":
                    continue
                if sys.platform != "darwin" and not (ROOT/"build"/(image+".sqfs")).is_file():
                    continue
            with self.subTest(image=image), Box(image,memory=256) as vm:
                vm.checked(op,source=init)
                r = vm.run_steps([dict(op=op,source=code),dict(op="read",path="absent"),
                                  dict(op="cell_close")],stop_on_error=False)
                self.assertFalse(r["ok"], r)
                self.assertTrue(r["rolled_back"],r)
                self.assertEqual(r["results"][0]["stdout"], "9\n")
                self.assertTrue(r["results"][0]["running"])
                self.assertEqual(vm.checked(op,source=show)["stdout"],"7\n")
                steps = [dict(op=op,source=show),dict(op="cell_close")]
                if op!="javascript":
                    steps.insert(0,dict(op=op,source=code,forked=True))
                r=vm.run_steps(steps)
                self.assertTrue(r["ok"],r)
                self.assertEqual(r["results"][-2]["stdout"],"7\n")

    @unittest.skipUnless(sys.platform == "linux", "MCP requires Linux")
    def test_nested_catalog(self):
        def call(name, **args):
            return dict(method="tools/call",params={"name":name,"arguments":args})
        write=dict(op="write",path="x",data="before")
        read=dict(op="read",path="x")
        calls = [dict(method="initialize",params={}),dict(method="tools/list"),
                 call("run_steps", steps=[write,read])]
        for forbidden in [dict(op="exec",cmd="touch nope"),dict(op="shell",source="touch nope"),
                          dict(op="write",path="x",data="bad",extra=1),dict(op="read",path="x",cmd="rm x"),
                          dict(op="snapshot",name="nope"),dict(op="run_steps",steps=[write])]:
            calls.append(call("run_steps", steps=[dict(write,data="bad"),forbidden]))
        calls.extend([call("run_steps",steps=[dict(write,data="bad")],atomic=False),call("read",path="x")])
        p = subprocess.run([ROOT/"bloodbox","mcp","alpine","--tools","read,write,run_steps"],cwd=ROOT,
            timeout=30,check=True,capture_output=True,text=True,
            input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n" for i,q in enumerate(calls)))
        replies = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual(len(replies),len(calls))
        self.assertEqual({tool["name"] for tool in replies[1]["result"]["tools"]},{"read","write","run_steps"})
        for r in replies[3:-1]:
            self.assertEqual(r["error"]["code"], -32602,r)
        def output(r):
            return json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(output(replies[2])["results"][1]["stdout"],"before")
        self.assertEqual(output(replies[-1])["stdout"],"before")


class AsyncSteps(unittest.IsolatedAsyncioTestCase):
    async def test_mixed(self):
        async with AsyncBox() as vm:
            r = await vm.run_steps(edit("branch"))
            self.assertEqual(r["results"][-1]["stdout"],"ranch")
            self.assertEqual(await vm.read("src"),"branch")
