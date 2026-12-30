"""Interpreter cells are real in-guest processes, including across VM forks."""
import base64
import json
import os
import subprocess
import unittest
import uuid

from bloodbox import Box, ROOT


def image(name):
    return unittest.skipUnless((ROOT / f"build/{name}.sqfs").is_file(), "run make dev-images")


class Cells(unittest.TestCase):
    def test_absent_runtime(self):
        with Box() as vm:
            for run in (vm.python, vm.javascript):
                self.assertFalse(run("")["ok"])
                self.assertFalse(run("#" * 262145)["ok"])
                r = run("print(1)")
                self.assertEqual((r["running"], r["code"]), (False, 127), r)
            vm.cell_close()
            self.assertTrue(vm.exec("true")["ok"])

    @image("python")
    def test_python_branches_and_shell(self):
        name = "cells-" + uuid.uuid4().hex
        with Box("python", memory=192) as vm:
            initial = vm.python("import os, math; a = [1]; print(os.getuid(), int(math.sqrt(100)))")
            self.assertEqual(initial["stdout"], "1000 10\n", initial)
            self.assertTrue(initial["running"])
            self.assertEqual(vm.exec("printf book >note; sleep 20", timeout_ms=100)["code"], 124)
            self.assertEqual(vm.python("print(open('note').read())")["stdout"], "book\n")
            self.assertFalse(vm.javascript("console.log(2)")["ok"])
            vm.snapshot(name)
            try:
                with vm.attempt():
                    vm.python("a.append(2); open('note', 'w').write('try')")
                    self.assertEqual(vm.read("note"), "try")
                    with vm.fork() as child:
                        self.assertEqual(child.python("a.append(3); print(a)")["stdout"], "[1, 2, 3]\n")
                        child.cell_close()
                        self.assertEqual(child.python("print('a' in globals())")["stdout"], "False\n")
                    self.assertEqual(vm.python("print(a)")["stdout"], "[1, 2]\n")
                self.assertEqual(vm.read("note"), "book")
                self.assertEqual(vm.python("print(a)")["stdout"], "[1]\n")
                vm.python("a.append(9)")
                vm.cell_close()
                vm.restore(name)
                self.assertEqual(vm.python("print(a, int(math.sqrt(4)))")["stdout"], "[1] 2\n")
                with Box("python", memory=192, snapshot=name) as child:
                    self.assertEqual(child.python("print(a)")["stdout"], "[1]\n")
            finally:
                vm.delete(name)

    @image("python")
    def test_python_capture_and_deadline(self):
        with Box("python", memory=192) as vm:
            code = ("import os, sys, subprocess; x='hé🩸'; "
                    "subprocess.run(['sh','-c','printf begin']); "
                    "sys.stdout.buffer.write(bytes(range(256))*3000); "
                    "sys.stderr.buffer.write(bytes(range(256))*2000)")
            r = vm.python(code, limit=37, capture="head_tail", base64=True)
            self.assertTrue(r["ok"], r)
            for stream, original in [("stdout", b"begin" + bytes(range(256))*3000),
                                     ("stderr", bytes(range(256))*2000)]:
                self.assertEqual(base64.b64decode(r[stream]), original[:18]+original[-19:])
                self.assertEqual(r[stream + "_total_bytes"], len(original))
                self.assertEqual(r[stream + "_split"], 18)
            src = "print(x)\n#"
            self.assertEqual(vm.python(src.ljust(262144))["stdout"], "hé🩸\n")
            for src, msg in [("print(1/0)", "ZeroDivisionError"), ("if :", "SyntaxError")]:
                r = vm.python(src)
                self.assertFalse(r["ok"])
                self.assertTrue(r["running"])
                self.assertIn(msg, r["stderr"])
                self.assertNotIn("in evaluate", r["stderr"])
            self.assertEqual(vm.python("raise SystemExit(4)")["code"], 4)
            self.assertEqual(vm.python("print(x)")["stdout"], "hé🩸\n")
            vm.mark()
            r = vm.python('subprocess.Popen(["sleep","60"])\nwhile True: pass', timeout_ms=150)
            self.assertTrue(r["timed_out"], r)
            self.assertFalse(r["running"])
            self.assertTrue(vm.exec('! pidof sleep')["ok"])
            self.assertEqual(vm.python("print('x' in globals())")["stdout"], "False\n")
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.python("print(x)")["stdout"], "hé🩸\n")
            self.assertFalse(vm.python("os._exit(5)")["running"])
            self.assertEqual(vm.python("print(7)")["stdout"], "7\n")

    @image("node")
    def test_javascript_promises_and_fork(self):
        with Box("node", memory=256) as vm:
            r = vm.javascript("const fs=require('node:fs'); let x={n:17}; console.log(process.getuid())")
            self.assertEqual(r["stdout"], "1000\n", r)
            src = "new Promise(ok => setTimeout(() => { console.log(++x.n); ok() }, 10))"
            self.assertEqual(vm.javascript(src)["stdout"], "18\n")
            vm.write("text", "payload")
            self.assertEqual(vm.javascript("console.log(fs.readFileSync('text','utf8'))")["stdout"], "payload\n")
            replies = vm.batch([dict(op="javascript", source="x.n = 0"),
                                dict(op="javascript", source="throw new Error('test')")], atomic=True)
            self.assertIn("Error: test", replies[1]["stderr"])
            with vm.fork() as child:
                self.assertEqual(child.javascript("console.log(++x.n)")["stdout"], "19\n")
            self.assertEqual(vm.javascript("console.log(x.n)")["stdout"], "18\n")
            r = vm.javascript("process.stdout.write('A'.repeat(1000000)+'end')", limit=3, capture="tail")
            self.assertEqual((r["stdout"], r["stdout_total_bytes"]), ("end", 1000003), r)
            r = vm.javascript("while (true) {}", timeout_ms=120)
            self.assertTrue(r["timed_out"])
            self.assertFalse(r["running"])
            self.assertTrue(vm.exec("true")["ok"])
            vm.cell_close()

    @image("python")
    def test_mcp(self):
        requests = [dict(method="initialize")]
        for op, args in [("python", {"source": "n=21"}), ("mark", {}),
                         ("python", {"source": "n*=2"}), ("rewind", {}),
                         ("python", {"source": "print(n)"}), ("cell_close", {}),
                         ("python", {"source": "print(0)", "op": "stop"})]:
            requests.append(dict(method="tools/call", params={"name": op, "arguments": args}))
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, **r)) for i,r in enumerate(requests)]
        data = subprocess.run([ROOT/"bloodbox","mcp","python"], cwd=ROOT, timeout=20,
                              input="\n".join(lines)+"\n", text=True, capture_output=True, check=True,
                              env={**os.environ,"BLOODBOX_MEMORY_MIB":"192"})
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        self.assertEqual(len(replies), len(requests))
        def result(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])
        self.assertTrue(result(1)["running"])
        self.assertEqual(result(5)["stdout"], "21\n")
        self.assertFalse(result(6)["running"])
        self.assertEqual(replies[7]["error"]["code"], -32602)
