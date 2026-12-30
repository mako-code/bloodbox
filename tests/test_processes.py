"""Live binary process pipes, queue ownership and snapshot continuity."""
import asyncio
import json
import subprocess
import unittest
import uuid

from bloodbox import (Box, AsyncBox, ROOT, ToolError, ProcessPaused, ProcessTimeout,
                      ProcessLimit)

KERNELS = [None] + (["ubuntu"] if (ROOT / "build/kernels/ubuntu/initrd").is_file() else [])
PYTHON = unittest.skipUnless((ROOT / "build/python.sqfs").is_file(), "make dev-images")
SMP = (ROOT / "build/vmlinux-smp").is_file()


class Processes(unittest.TestCase):
    def test_shutdown_and_cleanup_preserve_first_failure(self):
        with Box() as vm:
            with vm.popen("cat") as p:
                vm.stop()
                p.close()
                vm.connection(1).close()
                self.assertFalse(vm.call("process_close", process=0)["ok"])
                self.assertFalse(vm.call("disconnect", connection=1 << 48)["ok"])
            vm.boot()
            with self.assertRaisesRegex(RuntimeError, "^original failure$") as caught:
                with vm.popen("sleep 2") as p:
                    vm.pause()
                    raise RuntimeError("original failure")
            if hasattr(caught.exception, "add_note"):
                self.assertIn("cleanup failed", caught.exception.__notes__[0])
            vm.resume()
            p.close()
            self.assertEqual(vm.processes(), [])

    def test_scoped_slots_and_errors(self):
        with Box() as vm:
            self.assertEqual(vm.processes(), [])
            for pid in (0, 1 << 48, -1, True):
                with self.assertRaises(ValueError):
                    vm.attach_process(pid)
                self.assertFalse(vm.call("process_start", process=pid, cmd=":")["ok"])
            with self.assertRaises(ToolError) as fail:
                vm.popen(["/definitely-not-here/pytest"])
            self.assertEqual(fail.exception.result["code"], 127)
            with self.assertRaises(ToolError):
                vm.popen("echo no", cwd="../root")
            self.assertEqual(vm.processes(), [])
            with vm.start_job("sleep 30", slot=8):
                with self.assertRaises(ToolError):
                    vm.popen("cat", slot=8)
                active = [vm.popen(["cat"]) for _ in range(7)]
                self.assertEqual([p.slot for p in active], list(range(7, 0, -1)))
                with self.assertRaises(ToolError):
                    vm.popen("ls")
                with self.assertRaises(ToolError):
                    vm.start_job("ls", slot=2)
                self.assertFalse(vm.call("process_start", process=active[0].id, cmd=":")["ok"])
                self.assertFalse(vm.call("job_stop", slot=2)["ok"])
                self.assertEqual([job["slot"] for job in vm.jobs()], [8])
                self.assertEqual([p["slot"] for p in vm.processes()], list(range(1,8)))
                for i, p in enumerate(active):
                    self.assertEqual(p.communicate(str(i)).stdout, str(i).encode())
                self.assertEqual(len(vm.processes()), 7)
                for p in active:
                    p.close()
                    p.close()
                    with self.assertRaises(ToolError):
                        p.io()
                with vm.popen("cat", slot=1) as new:
                    active[-1].close()
                    self.assertEqual(new.communicate("ok").stdout, b"ok")
                self.assertEqual(vm.processes(), [])
                self.assertTrue(vm.jobs()[0]["running"])
            self.assertEqual(vm.jobs(), [])

    def test_split_streams_and_short_input(self):
        for kernel in KERNELS:
            with self.subTest(kernel=kernel), Box(kernel=kernel) as vm:
                self.assertTrue(vm.exec("mkdir src")["ok"])
                with vm.popen(["sh", "-c", 'printf "%s" "$PROJECT:$PWD"; printf XYZ >&2; cat; exit 29'],
                              env={"PROJECT":"λ"}, cwd="src") as p:
                    out, err = bytearray(), bytearray()
                    data = bytearray(b"z\0\n\xff")
                    for _ in range(100):
                        got = p.io(bytes(data), limit=1, shutdown=True, wait_ms=250)
                        del data[:got.accepted]
                        self.assertLessEqual(max(len(got.stdout),len(got.stderr)), 1)
                        out += got.stdout
                        err += got.stderr
                        if got.done:
                            break
                    self.assertTrue(got.done and got.stdin_closed)
                    self.assertEqual((got.code, got.returncode), (29, 29))
                    self.assertEqual(out, "λ:/workspace/src".encode() + b"z\0\n\xff")
                    self.assertEqual(err, b"XYZ")
                    self.assertTrue(p.io().done)
                    info, = vm.processes()
                    self.assertEqual(info, dict(slot=8, process=p.id, code=29, running=False, paused=False,
                                               stdin_closed=True, stdout_eof=True, stderr_eof=True,
                                               stdin_bytes=4, stdout_bytes=len(out), stderr_bytes=3))
                with vm.popen("exec 0<&-; printf closed; sleep 0.1; exit 13") as p:
                    self.assertEqual(p.io(wait_ms=2000).stdout, b"closed")
                    done = p.communicate(b"x" * 300000)
                    self.assertEqual((done.code,done.accepted), (13,0))
                    self.assertTrue(done.stdin_closed and done.done)
                self.assertEqual(vm.exec("printf alive")["stdout"], "alive")

    def test_limit_timeout_and_signal(self):
        with Box() as vm:
            with vm.popen("printf abc; printf 123 >&2; exit 11") as p:
                with self.assertRaises(ProcessLimit) as caught:
                    p.communicate(max_bytes=3)
                a = caught.exception.partial
                self.assertEqual(len(a.stdout) + len(a.stderr), 3)
                self.assertTrue(a.output_pending)
                b = p.communicate(max_bytes=3)
                self.assertEqual((a.stdout+b.stdout,a.stderr+b.stderr,b.code), (b"abc",b"123",11))
            with vm.popen("cat") as p:
                done = p.communicate("exactly", max_bytes=7)
                self.assertEqual(done.stdout, b"exactly")
                self.assertTrue(done.done)
            with vm.popen("printf start; sleep 15; printf end") as p:
                with self.assertRaises(ProcessTimeout) as caught:
                    p.communicate(timeout_ms=150)
                self.assertEqual(caught.exception.partial.stdout,b"start")
                self.assertTrue(caught.exception.partial.running)
                self.assertEqual(p.kill().code, 137)
                self.assertTrue(p.communicate(max_bytes=0).done)
            for method, code in (("interrupt",130),("terminate",143)):
                with vm.popen(["sleep","30"]) as p:
                    getattr(p, method)()
                    self.assertEqual(p.communicate(timeout_ms=3000).code, code)
            with vm.popen("sleep 60 & printf $! > child; wait") as p:
                self.assertTrue(vm.exec("until test -s child;do sleep 0.01;done")["ok"])
                self.assertTrue(p.pause().paused)
                self.assertTrue(p.io(wait_ms=0).paused)
                vm.export_changes()
                self.assertTrue(vm.processes()[0]["paused"])
                self.assertTrue(p.resume().running)
                self.assertTrue(p.pause().paused)
                with self.assertRaises(ProcessPaused):
                    p.communicate()
            # PID 1 can reap the killed orphan shortly after the reply.
            gone = "p=$(cat child);for i in $(seq 100);do test -e /proc/$p||exit 0;sleep 0.01;done;exit 1"
            self.assertTrue(vm.exec(gone)["ok"])

    @PYTHON
    def test_three_pipes_under_pressure(self):
        # The child fills both output pipes before it reads any input.
        program = ["python3", "-u", "-c", """
import os,sys
def send(fd, content):
    while content: content = content[os.write(fd,content):]
send(1,b'O'*300000)
send(2,b'E'*300000)
while part:=os.read(0,32768):
    send(1,part)
    send(2,part.translate(bytes(reversed(range(256)))))
sys.exit(24)
"""]
        payload = bytes(range(256)) * 12289
        for kernel in KERNELS:
            with self.subTest(kernel=kernel), Box("python", kernel=kernel, memory=384 if kernel else 128,
                                                  cpus=4 if SMP else 1) as vm, vm.popen(program) as p:
                done = p.communicate(payload, max_bytes=600000 + 2 * len(payload), timeout_ms=90000)
                self.assertTrue(done.done)
                self.assertEqual((done.code, done.accepted), (24,len(payload)))
                self.assertTrue(done.stdout == b"O"*300000+payload)
                self.assertTrue(done.stderr == b"E"*300000+bytes(reversed(range(256)))*12289)
                info, = vm.processes()
                self.assertEqual(info["stdin_bytes"],len(payload))
                self.assertEqual(info["stdout_bytes"],len(done.stdout))
                self.assertEqual(info["stderr_bytes"],len(done.stderr))

    def test_checkpointed_pipes(self):
        # Snapshot a paused tree with a partially accepted stdin and
        # undrained bytes on both output pipes. Continue along four timelines.
        for kernel in KERNELS:
            with self.subTest(kernel=kernel), Box(kernel=kernel, cpus=4 if SMP else 1) as vm, \
                    vm.popen("printf output; printf error >&2; touch launched; cat") as p:
                vm.checked("exec", cmd="until test -f launched; do sleep 0.01; done")
                self.assertTrue(p.pause().paused)
                data = bytes(range(256)) * 1024
                one = p.io(data, limit=1, shutdown=True)
                self.assertTrue(0 < one.accepted < len(data))
                self.assertFalse(one.stdin_closed)
                saved, = vm.processes()
                name = "pipe-" + uuid.uuid4().hex
                vm.snapshot(name)
                try:
                    def finish(guest, suffix):
                        self.assertEqual(guest.processes(), [saved])
                        with guest.attach_process(p.id) as x:
                            self.assertFalse(x.resume().paused)
                            response = x.communicate(suffix)
                            self.assertTrue(response.done)
                            self.assertEqual(response.accepted,len(suffix))
                            self.assertTrue(one.stdout + response.stdout == b"output"+data[:one.accepted]+suffix)
                            self.assertEqual(one.stderr + response.stderr, b"error")
                    with vm.fork() as child:
                        finish(child, b"child")
                    vm.mark()
                    finish(vm, b"original")
                    vm.rewind()
                    finish(vm, b"rewound")
                    vm.unmark()
                    vm.restore(name)
                    finish(vm, b"restored")
                finally:
                    vm.delete(name)

    @unittest.skipUnless((ROOT / "build/gcc.sqfs").is_file(), "make dev-images")
    def test_git_batch(self):
        with Box("gcc", memory=192) as vm:
            vm.checked("exec",cmd="git init -q")
            objects = []
            for index in range(20):
                blob = bytes(range(256)) * (index+1)
                stored = vm.exec(["git","hash-object","-w","--stdin"],stdin=blob)
                self.assertTrue(stored["ok"], stored["stderr"])
                oid = stored["stdout"].strip()
                objects.append((oid+"\n",f"{oid} blob {len(blob)}\n".encode()+blob+b"\n"))
            with vm.popen(["git","cat-file","--batch"]) as p:
                first = p.io(objects[0][0], wait_ms=5000, limit=3)
                self.assertEqual(first.stdout, objects[0][1][:3])
                with vm.fork() as other, other.attach_process(p.id) as copy:
                    right = copy.communicate(objects[-1][0])
                    self.assertEqual(right.stdout,objects[0][1][3:]+objects[-1][1])
                left = p.communicate("".join(x[0] for x in objects[1:]))
                self.assertEqual(left.code, 0)
                self.assertTrue(first.stdout+left.stdout==b"".join(x[1] for x in objects))

    def test_mcp(self):
        def call(name, **args):
            return {"method":"tools/call","params":{"name":name,"arguments":args}}
        reqs = [{"method":"initialize","params":{}},{"method":"tools/list"},
                call("process_start",process=4,cmd="cat",op="restore"),
                call("process_start",process=4,cmd="cat",slot=3),
                call("process_io",process=4,stdin="abc",limit=3,wait_ms=2000),
                call("process_signal",process=4,action="pause"),call("processes"),
                call("process_signal",process=4,action="resume"),
                call("process_io",process=4,shutdown=True,wait_ms=2000),
                call("process_close",process=4),call("processes")]
        rows=subprocess.run([ROOT/"bloodbox","mcp","alpine"],cwd=ROOT, timeout=30, check=True,
                input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n" for i,q in enumerate(reqs)),
                capture_output=True,text=True)
        replies=[json.loads(r) for r in rows.stdout.splitlines()]
        self.assertIn("process_io",{t["name"] for t in replies[1]["result"]["tools"]})
        self.assertEqual(replies[2]["error"]["code"], -32602)
        def value(index):
            self.assertFalse(replies[index]["result"]["isError"])
            return json.loads(replies[index]["result"]["content"][0]["text"])
        self.assertEqual(value(3)["slot"],3)
        self.assertEqual(value(4)["stdout"],"abc")
        self.assertEqual(value(4)["input_bytes"],3)
        self.assertTrue(value(6)["processes"][0]["paused"])
        self.assertTrue(value(8)["stdout_eof"])
        self.assertEqual(value(10)["processes"],[])


class AsyncProcesses(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_and_fork(self):
        async with AsyncBox() as vm:
            async with await vm.popen("cat") as p:
                self.assertTrue((await p.pause()).paused)
                self.assertEqual((await vm.processes())[0]["process"],p.id)
                async with await vm.fork() as child, child.attach_process(p.id) as other:
                    await other.resume()
                    self.assertEqual((await other.communicate("b")).stdout,b"b")
                await p.resume()
                self.assertEqual((await p.communicate("a")).stdout,b"a")
            async with await vm.popen("sleep 30") as p:
                t=asyncio.create_task(p.communicate(timeout_ms=60000))
                await asyncio.sleep(.075)
                t.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t
                self.assertTrue(vm.closed)
