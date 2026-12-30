"""One trial per restored guest state, including live interpreters and disks."""
import asyncio
import base64
import json
import subprocess
import time
import unittest
import uuid

from bloodbox import Box, AsyncBox, ToolError, Volume, ROOT


class Trials(unittest.TestCase):
    def test_trial_and_nested_mark(self):
        with Box() as vm:
            vm.write("initial", "keep")
            self.assertFalse(vm.call("trial", cmd="touch no", to_mark=True)["ok"])
            self.assertFalse(vm.call("read", path="no")["ok"])
            vm.mark()
            vm.write("initial", "changed")
            vm.shell("NAME=old")
            r = vm.trial("NAME=new; echo $NAME; rm initial; return 37", language="shell")
            self.assertEqual((r["code"],r["stdout"]), (37, "new\n"))
            self.assertNotIn("running", r)
            self.assertIn("rewind_us", r)
            self.assertEqual(vm.read("initial"), "changed")
            self.assertEqual(vm.shell("printf %s $NAME")["stdout"], "old")
            self.assertTrue(vm.trial("rm initial; sleep 6", timeout_ms=45)["timed_out"])
            self.assertEqual(vm.read("initial"), "changed")
            raw = b"\xffx\0"*80000
            r = vm.trial(["sh","-c","cat; echo $N >&2"],stdin=raw,env={"N":"8"},limit=len(raw),base64=True)
            self.assertTrue(r["ok"],r["stderr"])
            self.assertEqual(base64.b64decode(r["stdout"]),raw)
            self.assertEqual(base64.b64decode(r["stderr"]),b"8\n")
            vm.rewind()
            self.assertEqual(vm.read("initial"), "keep")
            vm.unmark()
            with self.assertRaises(ValueError):
                vm.trial(":",language="restore")
            with self.assertRaises(ValueError):
                vm.trial(":",to_mark=True)

    def test_bounded_ordered_workers_and_change_sets(self):
        with Box("ubuntu") as vm:
            vm.checked("shell", source="n=22")
            vm.write("origin","hello\n")
            with vm.template(warmup=":", warmup_op="shell") as seed:
                with self.assertRaises(ToolError):
                    seed.rollouts(2, warmup="exit 9")
                g = seed.rollouts(3, language="shell", warmup="n=100; touch temporary")
        with g:
            self.assertEqual(len(g._idle),3)
            scripts = [f'test ! -f temporary && test "$n" = 22 || return 88; '
                       f'n=$((n+{i})); echo "$n"; touch temporary' for i in range(84)]
            results = g.map(iter(scripts))
            self.assertTrue(all(r["ok"] and "rewind_us" in r for r in results))
            self.assertEqual([r["stdout"] for r in results],[f"{22+i}\n" for i in range(len(scripts))])
            self.assertTrue(g.run("exec sleep 20", timeout_ms=45)["timed_out"])
            self.assertEqual(g.run("printf %s $n")["stdout"], "22")
            plans = [[{"op":"edit","path":"origin","old":"hello","data":f"text{i}"},
                      {"op":"exec","cmd":"echo artifact >new; false"},
                      {"op":"read","path":"origin"}] for i in range(18)]
            for i,out in enumerate(g.plans(plans, changes=True)):
                self.assertFalse(out.ok)
                self.assertIn("+artifact",out.changes.diff())
                self.assertIn("+text"+str(i),out.changes.diff())
                self.assertEqual(out.replies[2]["stdout"], f"text{i}\n")
            self.assertEqual(g.steps([{"op":"changes"}]).replies[0]["scan"]["entries"][0]["path"], "origin")
            with self.assertRaises(ValueError):
                g.steps([{"op":"mark"}])
            self.assertEqual(g.run("cat origin; test ! -f new",language="exec")["stdout"], "hello\n")
        with self.assertRaises(RuntimeError):
            g.run(":")
        g.close()

    def test_controller_replacement_and_no_replay(self):
        with Box() as vm, vm.template() as seed, seed.rollouts() as g:
            old = g._idle[0]
            old.process.kill()
            old.process.wait()
            with self.assertRaises((BrokenPipeError,RuntimeError)):
                g.run("touch file")
            self.assertTrue(g.run("test ! -f file")["ok"])
            self.assertNotEqual(old.process.pid, g._idle[0].process.pid)
            self.assertEqual(g.run("exit 36")["code"],36)
            self.assertIn("rewind_us",g.run(":"))
            with self.assertRaises(ValueError):
                g.map("echo no")
            self.assertEqual(g.map([]), [])

    def test_captured_job_and_unique_randomness(self):
        with Box() as vm, vm.start_job("printf ready; exec sleep 60",slot=6) as job:
            self.assertEqual(job.poll(wait_ms=90)["stdout"],"ready")
            with vm.template() as seed, seed.rollouts(2) as g:
                script = "pidof sleep >/dev/null && cat /proc/sys/kernel/random/uuid && kill $(pidof sleep)"
                results = g.map([script]*50)
                self.assertTrue(all(r["ok"] for r in results))
                self.assertEqual(len({uuid.UUID(r["stdout"].strip()) for r in results}),len(results))
                self.assertEqual(len([v for v in g._idle if v is not None]),2)
                self.assertTrue(job.poll()["running"])

    @unittest.skipUnless((ROOT/"build/python.sqfs").is_file(), "make dev-images")
    def test_trained_python_branches_and_aborts(self):
        with Box("python", memory=128) as vm:
            vm.checked("python", source="import os; data=[2,4,8]")
            with vm.template(warmup="print(sum(data))", warmup_op="python") as seed:
                with seed.rollouts(3, language="python") as g:
                    results = g.map([f'data.append({i});print(sum(data))' for i in range(216)])
                    self.assertEqual([r["stdout"] for r in results],[f"{14+i}\n" for i in range(216)])
                    self.assertFalse(g.run("data.clear(); raise RuntimeError()")["ok"])
                    self.assertFalse(g.run("os._exit(5)")["ok"])
                    samples = g.map(["print(os.urandom(16).hex(), len(data))"]*96)
                    self.assertEqual(len({r["stdout"] for r in samples}),96)
                    self.assertTrue(all(r["stdout"].endswith(" 3\n") for r in samples))

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").is_file(), "make storage")
    def test_volume_and_large_mailbox(self):
        disk = Volume.create("trial-"+uuid.uuid4().hex,64)
        self.addCleanup(disk.delete)
        with Box(volume=disk, memory=128) as vm:
            vm.checked("exec",cmd="echo base >/data/value; sync")
            with vm.template() as seed, seed.rollouts(2) as g:
                for i in range(5):
                    request = bytes([i+42])*262144
                    scripts = [["sh","-c",'test "$(cat /data/value)" = base && '
                                'cat >/data/value && sync && cat /data/value']] * 2
                    for r in g.map(scripts,stdin=request,limit=262144,base64=True):
                        self.assertTrue(r["ok"])
                        self.assertEqual(base64.b64decode(r["stdout"]),request)
                    self.assertEqual(g.run("cat /data/value")["stdout"],"base\n")
            self.assertEqual(vm.exec("cat /data/value")["stdout"],"base\n")

    def test_cancel_async_runs(self):
        async def run():
            async with AsyncBox() as vm:
                self.assertEqual((await vm.trial("echo 2"))["stdout"],"2\n")
                async with await vm.template() as seed, await seed.rollouts(2) as group:
                    out = await group.map(["echo a","echo b"])
                    self.assertEqual([r["stdout"] for r in out],["a\n","b\n"])
                    guests = list(group._group._idle)
                    pending = asyncio.create_task(group.map(["sleep 30"]*3,timeout_ms=60000))
                    await asyncio.sleep(.075)
                    start = time.monotonic()
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    self.assertLess(time.monotonic() - start,4)
                    self.assertTrue(all(b.process.poll() is not None for b in guests))
                    async with await seed.branch() as child:
                        self.assertTrue((await child.exec(":"))["ok"])
        asyncio.run(run())

    def test_mcp_trial_never_consumes_the_model_mark(self):
        messages = [dict(method="initialize")]
        for op, args in [("mark",{}),("write",{"path":"original","data":"keep"}),
                         ("trial",{"language":"shell","source":"echo test; rm original"}),
                         ("read",{"path":"original"}),("trial",{"cmd":":","to_mark":True}),
                         ("rewind",{}),("read",{"path":"original"})]:
            messages.append(dict(method="tools/call", params={"name":op,"arguments":args}))
        cmd = [ROOT / "bloodbox","mcp","alpine"]
        data = subprocess.run(cmd, input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n"
                              for i,q in enumerate(messages)), cwd=ROOT, timeout=16, check=True,
                              capture_output=True,text=True)
        replies = [json.loads(l) for l in data.stdout.splitlines()]
        self.assertIn("rewind_us",replies[3]["result"]["content"][0]["text"])
        self.assertIn("keep",replies[4]["result"]["content"][0]["text"])
        self.assertEqual(replies[5]["error"]["code"], -32602)
        self.assertFalse(replies[6]["result"]["isError"])
        self.assertTrue(replies[7]["result"]["isError"])
