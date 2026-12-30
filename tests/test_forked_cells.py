"""Disposable interpreters inherit state while sharing guest files."""
import asyncio
import json
import subprocess
import unittest

from bloodbox import Box, AsyncBox, ROOT


PYTHON = (ROOT / "build/python.sqfs").is_file()
SMP = (ROOT / "build/vmlinux-smp").is_file()


class DisposableShell(unittest.TestCase):
    def test_subshell_state_exit_exec_and_capture(self):
        for image in ("alpine", "ubuntu"):
            for transport in ("pipe", "shared"):
                with self.subTest(image=image, transport=transport), Box(image, transport=transport) as vm:
                    result = vm.shell('mkdir sub; cd sub; x=seed; f() { printf "%s" "$x"; }; echo $$')
                    self.assertTrue(result["ok"], result)
                    pid = result["stdout"]
                    child = vm.shell('f; x=other; printf "$x" > file; cd /; exit 93', forked=True)
                    self.assertEqual((child["stdout"], child["code"], child["running"]), ("seed",93,True), child)
                    self.assertEqual(vm.read("sub/file"), "other")
                    self.assertEqual(vm.shell("f; pwd; echo $$")["stdout"], "seed/workspace/sub\n" + pid)
                    child = vm.shell("exec sh -c 'printf abcdef; printf 012345 >&2; exit 47'",
                                     forked=True, capture="head_tail", limit=4)
                    self.assertEqual((child["stdout"], child["stderr"], child["code"]), ("abef","0145",47), child)
                    self.assertEqual(child["stdout_total_bytes"], 6)
                    child = vm.shell(("f; return 42\n#").ljust(262144), forked=True)
                    self.assertEqual((child["stdout"], child["code"]), ("seed",42), child)
                    self.assertEqual(vm.shell("echo $$")["stdout"], pid)

    def test_only_disposable_descendants_are_killed(self):
        for cpus in ([1,4] if SMP else [1]):
            with self.subTest(cpus=cpus), Box(memory=128, cpus=cpus) as vm, vm.start_job("sleep 60") as job:
                parent = int(vm.shell("sleep 60 & echo $!")["stdout"])
                for _ in range(8):
                    child = vm.shell("sleep 60 & echo $!", forked=True)
                    self.assertTrue(child["ok"], child)
                    pid = int(child["stdout"])
                    self.assertTrue(vm.exec(f"kill -0 {parent} && ! kill -0 {pid} 2>/dev/null")["ok"])
                self.assertTrue(job.poll()["running"])
                timed = vm.shell("sleep 60 & wait", forked=True, timeout_ms=100)
                self.assertEqual((timed["timed_out"], timed["running"], timed["code"]), (True,False,124), timed)
                self.assertTrue(job.poll()["running"])
                self.assertTrue(vm.shell("echo alive", forked=True)["ok"])
                self.assertTrue(vm.exec(f"! kill -0 {parent} 2>/dev/null")["ok"])

    def test_guest_and_interpreter_rollback(self):
        with Box() as vm:
            vm.shell("value=50; echo before > state")
            vm.mark()
            actions = [dict(op="shell", source="value=99; echo $value > state", forked=True),
                       dict(op="shell", source="cat state; echo $value")]
            self.assertEqual(vm.batch(actions)[1]["stdout"], "99\n50\n")
            vm.rewind()
            self.assertEqual(vm.read("state"), "before\n")
            vm.unmark()
            with vm.fork() as child:
                r = child.shell("echo $value; echo child > state; value=96", forked=True)
                self.assertEqual(r["stdout"], "50\n", r)
                self.assertEqual(child.shell("cat state; echo $value")["stdout"], "child\n50\n")
            self.assertEqual(vm.read("state"), "before\n")
            for op, args in [("javascript",dict(source="1")), ("exec",dict(cmd="echo abc")), ("mark",{})]:
                r = vm.call(op, forked=True, **args)
                self.assertFalse(r["ok"], r)
                self.assertIn("forked",r["error"])

    def test_async_and_mcp(self):
        async def run():
            async with AsyncBox() as vm:
                await vm.shell("n=14")
                result = await vm.shell("n=$((n+1)); echo $n", forked=True)
                self.assertEqual(result["stdout"], "15\n")
                self.assertEqual((await vm.shell("echo $n"))["stdout"], "14\n")
        asyncio.run(run())
        messages = [dict(id=0, jsonrpc="2.0", method="initialize"),
                    dict(id=1, jsonrpc="2.0", method="tools/list")]
        for name, args in [("shell",dict(source="key=start")),
                           ("shell",dict(source="key=end; exit 35",forked=True)),
                           ("shell",dict(source="echo $key")),
                           ("javascript",dict(source="1",forked=True))]:
            messages.append(dict(id=len(messages), jsonrpc="2.0", method="tools/call",
                                 params={"name":name, "arguments":args}))
        data = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=30, check=True,
                              input="".join(json.dumps(s)+"\n" for s in messages), capture_output=True, text=True)
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        schemas = {t["name"]:t["inputSchema"]["properties"] for t in replies[1]["result"]["tools"]}
        for name in ("shell", "python"):
            self.assertEqual(schemas[name]["forked"]["type"], "boolean")
        self.assertNotIn("forked", schemas["javascript"])
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"])["code"], 35)
        self.assertEqual(json.loads(replies[4]["result"]["content"][0]["text"])["stdout"], "start\n")
        self.assertEqual(replies[5]["error"]["code"], -32602)


@unittest.skipUnless(PYTHON, "run make dev-images")
class DisposablePython(unittest.TestCase):
    def test_globals_and_status(self):
        for transport in ("pipe", "shared"):
            with self.subTest(transport=transport), Box("python", memory=128, transport=transport) as vm:
                setup = vm.python("import os, json\nvalues = [41]\nprint(os.getpid())")
                pid = int(setup["stdout"])
                cell = vm.python("values.append(42); print(os.getpid(), json.dumps(values)); "
                                 "open('ok','w').write('yes'); os.chdir('/'); raise SystemExit(75)", forked=True)
                self.assertEqual((cell["running"],cell["code"]), (True,75), cell)
                child, values = cell["stdout"].split(" ",1)
                self.assertNotEqual(int(child),pid)
                self.assertEqual(json.loads(values),[41,42])
                self.assertEqual(vm.read("ok"),"yes")
                for code, expected in [("1/0",1),("os._exit(87)",87),("os.kill(os.getpid(), 9)",137)]:
                    result = vm.python(code, forked=True)
                    self.assertEqual((result["code"],result["running"]), (expected,True), result)
                out = vm.python("print(os.getpid(), values, os.getcwd())")
                self.assertEqual(out["stdout"], f"{pid} [41] /workspace\n")
                large = vm.python(("print('a'*300000)\n#").ljust(262144), forked=True, limit=8, capture="tail")
                self.assertEqual((large["stdout_total_bytes"],large["stdout"]), (300001,"aaaaaaa\n"),large)

    def test_no_fork_with_live_python_threads(self):
        with Box("python", memory=128) as vm:
            self.assertTrue(vm.python("import threading\nstop = threading.Event()\n"
                                     "t = threading.Thread(target=stop.wait)\nt.start()")["ok"])
            blocked = vm.python("print('never')", forked=True)
            self.assertEqual((blocked["code"], blocked["stdout"], blocked["running"]), (125,"",True), blocked)
            self.assertIn("single-threaded",blocked["stderr"])
            self.assertTrue(vm.python("stop.set(); t.join()")["ok"])
            self.assertEqual(vm.python("print('ready')", forked=True)["stdout"], "ready\n")

    def test_detached_writer_and_vm_fork(self):
        with Box("python",memory=192) as vm:
            self.assertTrue(vm.python("import os, subprocess, time\nx=37")["ok"])
            result = vm.python("p=subprocess.Popen(['sleep','60'],start_new_session=True); print(p.pid)",forked=True)
            pid = int(result["stdout"])
            self.assertTrue(vm.exec(f"! kill -0 {pid} 2>/dev/null")["ok"])
            with vm.fork() as child:
                self.assertTrue(child.python("x*=2")["ok"])
                self.assertEqual(child.python("print(x); x=1", forked=True)["stdout"], "74\n")
                self.assertEqual(child.python("print(x)")["stdout"], "74\n")
            self.assertEqual(vm.python("print(x)")["stdout"], "37\n")
            result = vm.python("time.sleep(30)", forked=True, timeout_ms=120)
            self.assertEqual((result["timed_out"],result["running"]), (True,False), result)
            self.assertEqual(vm.python("print('x' in globals())")["stdout"], "False\n")
