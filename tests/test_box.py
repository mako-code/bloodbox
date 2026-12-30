"""Real KVM integration tests. No host-shell fallback."""
import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import unittest
import uuid

from bloodbox import Box, ROOT


def unique():
    return "test-" + uuid.uuid4().hex


class SandboxTests(unittest.TestCase):
    def test_distributions_and_identity(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                r = box.checked("exec", cmd='. /etc/os-release; printf "%s %s %s" "$ID" "$(id -u)" "$PWD"')
                self.assertEqual(r["stdout"], f"{image} 1000 /workspace")
                box.checked("exec", cmd="test ! -e /dev/mem && test ! -e /dev/bloodbox")
                box.checked("exec", cmd="grep -q '^CapEff:.*0000000000000000$' /proc/self/status")
                box.checked("exec", cmd="grep -q '^CapPrm:.*0000000000000000$' /proc/self/status")
                box.checked("exec", cmd="grep -q '^CapBnd:.*0000000000000000$' /proc/self/status")
                box.checked("exec", cmd="grep -q '^CapAmb:.*0000000000000000$' /proc/self/status")
                box.checked("exec", cmd="test -z \"$(grep -v 'lo:' /proc/net/dev | tail -n +3)\"")
                self.assertNotEqual(box.exec("echo hi > /etc/probe")["code"], 0)
                status = Path(f"/proc/{box.process.pid}/status").read_text()
                self.assertIn("Seccomp:\t2", status)
                self.assertIn("NoNewPrivs:\t1", status)

    def test_tools(self):
        with Box() as box:
            box.write("a", "foo こんにちは\n")
            box.edit("a", "foo", "bar")
            self.assertEqual(box.read("a"), "bar こんにちは\n")
            self.assertFalse(box.call("edit", path="a", old="foo", data="oops")["ok"])
            box.write("mode", "echo 1")
            box.checked("exec", cmd="chmod 700 mode")
            box.edit("mode", "1", "2")
            box.checked("exec", cmd="test -x mode")
            box.write("overlap", "aaa")
            self.assertFalse(box.call("edit", path="overlap", old="aa", data="x")["ok"])
            box.write("dup", "two two")
            self.assertFalse(box.call("edit", path="dup", old="two", data="one")["ok"])
            self.assertEqual(box.read("dup"), "two two")
            data = bytes(range(256)) * 1024
            box.write("binary", data)
            self.assertEqual(box.read("binary", binary=True), data)
            part = box.checked("read", path="dup", offset=4, limit=2)
            self.assertEqual(part["stdout"], "tw")
            self.assertTrue(part["stdout_truncated"])
            missing = box.call("read", path="absent", limit=3)
            self.assertFalse(missing["ok"])
            self.assertTrue(missing["stderr_truncated"])
            box.checked("exec", cmd="mkdir folder")
            box.write("folder/nested", "ok")
            self.assertEqual(box.read("folder/nested"), "ok")
            for path in ["../bad", "/etc/passwd", "a/../b", "a\x00b", "./", ""]:
                self.assertFalse(box.call("read", path=path)["ok"])
            box.checked("exec", cmd="ln -s /etc/passwd outside; ln -s /tmp dir")
            self.assertFalse(box.call("read", path="outside")["ok"])
            self.assertFalse(box.call("write", path="dir/new", data="hi")["ok"])
            self.assertFalse(box.call("snapshot", name="../bad")["ok"])

    def test_read_many(self):
        with Box() as box:
            data = bytes(range(256)) * 512
            box.write("a", "hello 🩸")
            box.write("b", data)
            box.write("empty", "")
            self.assertEqual(box.read_many(["empty", "a"]), {"empty": "", "a": "hello 🩸"})
            self.assertEqual(box.read_many(["a", "b"], binary=True, limit=len(data)),
                             {"a": "hello 🩸".encode(), "b": data})
            box.write("second", data)
            r = box.call("read_many", paths=["b", "second", "absent"], limit=262144, base64=True)
            self.assertFalse(r["ok"])
            self.assertTrue(r["files"][1]["truncated"])
            self.assertIn("error", r["files"][2])
            with self.assertRaises(RuntimeError):
                box.read_many(["a", "absent"])
            with self.assertRaises(ValueError):
                box.read_many(["a", "b"], limit=5)
            for bad in [[], ["../test"], ["x\u0000x"], ["a"] * 129]:
                self.assertFalse(box.call("read_many", paths=bad)["ok"])
            box.checked("exec", cmd="i=0; while [ $i -lt 128 ]; do echo $i >$i; i=$((i+1)); done")
            expected = {str(i): f"{i}\n" for i in range(128)}
            self.assertEqual(box.read_many(expected.keys()), expected)

    def test_output_limits_and_timeout(self):
        with Box() as box:
            redir = box.checked("exec", cmd="printf hello > /dev/stdout; printf warn > /dev/stderr")
            self.assertEqual((redir["stdout"], redir["stderr"]), ("hello", "warn"))
            r = box.exec("printf abc; printf xyz >&2; exit 17", limit=2)
            self.assertEqual((r["code"], r["stdout"], r["stderr"]), (17, "ab", "xy"))
            self.assertTrue(r["stdout_truncated"] and r["stderr_truncated"])
            r = box.exec("sleep 20 & wait", timeout_ms=40)
            self.assertTrue(r["timed_out"], r)
            self.assertEqual(r["code"], 124)
            r = box.exec("yes output", limit=128, timeout_ms=100)
            self.assertTrue(r["timed_out"] and r["stdout_truncated"])
            self.assertEqual(box.checked("exec", cmd="printf recovered")["stdout"], "recovered")
            self.assertFalse(box.exec("true", limit=262145)["ok"])
            self.assertFalse(box.exec("true", timeout_ms=0)["ok"])

    def test_process_inputs(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                box.checked("exec", cmd="mkdir src; ln -s /tmp outside")
                args = ["sh", "-c", 'printf "%s|%s|%s|%s|" "$PWD" "$X" "$1" "$2"; cat',
                        "sh", "", "$(echo no)"]
                result = box.exec(args, cwd="src", env={"X": "one two"}, stdin="a\nb")
                self.assertEqual(result["stdout"], "/workspace/src|one two||$(echo no)|a\nb")
                self.assertEqual(box.exec('printf "%s.%s" "$PWD" "$X"')["stdout"], "/workspace.")
                payload = bytes(range(256)) * 1024
                binary = box.exec(["cat"], stdin=payload, base64=True, limit=len(payload))
                self.assertEqual(base64.b64decode(binary["stdout"]), payload)
                self.assertFalse(box.exec(["pwd"], cwd="../")["ok"])
                self.assertFalse(box.exec(["pwd"], cwd="outside")["ok"])
                self.assertFalse(box.exec(["echo", "a\0b"])["ok"])
                self.assertFalse(box.exec(["echo"], env={"A=B": "value"})["ok"])
                self.assertFalse(box.exec(cmd="true", argv=["true"])["ok"])
                self.assertFalse(box.exec(argv=["true"] * 257)["ok"])

    def test_snapshots_and_siblings(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as parent:
                names = [unique() for _ in range(3)]
                try:
                    parent.write("state", "base")
                    uid = parent.checked("exec", cmd="cat /proc/sys/kernel/random/boot_id")["stdout"]
                    parent.snapshot(names[0])
                    self.assertFalse(parent.call("snapshot", name=names[0])["ok"])
                    parent.write("state", "parent")
                    with Box(image, snapshot=names[0]) as child:
                        self.assertEqual(child.read("state"), "base")
                        self.assertEqual(child.checked("exec", cmd="cat /proc/sys/kernel/random/boot_id")["stdout"], uid)
                        child.write("state", "child")
                        child.snapshot(names[1])
                        child.write("more", "second")
                        child.snapshot(names[2])
                        self.assertEqual(parent.read("state"), "parent")
                        child.restore(names[1])
                        self.assertFalse(child.call("read", path="more")["ok"])
                        child.restore(names[2])
                        self.assertEqual(child.read("state"), "child")
                        self.assertEqual(child.read("more"), "second")
                    self.assertFalse(parent.call("restore", name=unique())["ok"])
                    self.assertEqual(parent.read("state"), "parent")
                    parent.restore(names[0])
                    self.assertEqual(parent.read("state"), "base")
                    with parent.fork() as branch:
                        branch.write("state", "fork")
                        self.assertEqual(branch.read("state"), "fork")
                        self.assertEqual(parent.read("state"), "base")
                finally:
                    for name in names:
                        parent.call("delete", name=name)

    def test_pause_and_park(self):
        with Box(memory=32) as box:
            name = unique()
            box.write("a", "saved")
            box.checked("pause")
            self.assertFalse(box.call("ping")["ok"])
            box.checked("resume")
            box.checked("park", name=name)
            try:
                self.assertFalse(box.call("read", path="a")["ok"])
                self.assertEqual(json.loads(box.checked("info")["stdout"])["state"], "stopped")
                box.restore(name)
                self.assertEqual(box.read("a"), "saved")
                self.assertEqual(box.checked("exec", cmd="cat a")["stdout"], "saved")
            finally:
                box.checked("delete", name=name)

    def test_hot_rewind(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                self.assertFalse(box.call("rewind")["ok"])
                box.checked("exec", cmd="echo ready >file")
                box.mark()
                self.assertFalse(box.call("mark")["ok"])
                self.assertFalse(box.call("trim")["ok"])
                random_ids = set()
                for i in range(10):
                    self.assertEqual(box.read("file"), "ready\n")
                    result = box.checked("exec", cmd=f"echo {i} >file; cat /proc/sys/kernel/random/uuid")
                    random_ids.add(result["stdout"])
                    box.write("binary", bytes([i]) * (20000 + i * 8192))
                    box.rewind()
                    self.assertFalse(box.call("read", path="binary")["ok"])
                self.assertEqual(len(random_ids), 10)
                box.write("file", "keep")
                box.unmark()
                self.assertFalse(box.call("rewind")["ok"])
                self.assertEqual(box.read("file"), "keep")
                box.mark()
                box.write("file", "reset")
                box.rewind()
                self.assertEqual(box.read("file"), "keep")

    def test_rewind_after_snapshot_and_trim(self):
        name, save = unique(), unique()
        with Box(memory=96) as b:
            data = bytes(range(256)) * 1024
            b.write("bytes", data)
            b.trim()
            self.assertEqual(b.read("bytes", binary=True), data)
            b.snapshot(name)
            try:
                b.restore(name)
                b.checked("delete", name=name)
                b.write("file", "branch")
                b.mark()
                b.checked("exec", cmd="rm bytes file; dd if=/dev/zero of=tmp bs=1M count=8")
                b.rewind()
                self.assertEqual(b.read("file"), "branch")
                self.assertEqual(b.read("bytes", binary=True), data)
                b.unmark()
                b.trim()
                b.snapshot(save)
                b.rewind()
                self.assertFalse(b.call("read", path="file")["ok"])
                self.assertEqual(b.read("bytes", binary=True), data)
                b.restore(save)
                self.assertEqual(b.read("file"), "branch")
                self.assertFalse(b.call("read", path="tmp")["ok"])
                self.assertEqual(b.read("bytes", binary=True), data)
            finally:
                b.call("delete", name=name)
                b.call("delete", name=save)

    def test_templates_and_pool(self):
        baseline = len(os.listdir("/proc/self/fd"))
        with Box() as source:
            source.write("tag", "initial")
            seed = source.template()
            source.write("tag", "parent")
            self.assertEqual(source.read("tag"), "parent")
        with seed:
            with self.assertRaises(PermissionError):
                os.pwrite(seed._file.fileno(), b"X", 0)
            with seed.branch() as child:
                self.assertEqual(child.read("tag"), "initial")
                child.write("tag", "second")
                with child.template() as other, other.branch() as grandchild:
                    self.assertEqual(grandchild.read("tag"), "second")
                child.rewind()
                self.assertEqual(child.read("tag"), "initial")
            with self.assertRaises(RuntimeError):
                seed.pool(2, warmup="exit 9")
            pool = seed.pool(2)
        with pool:
            with pool.acquire() as first, pool.acquire() as second:
                first.write("tag", "first")
                self.assertEqual(second.read("tag"), "initial")
                with self.assertRaises(TimeoutError), pool.acquire(timeout=0):
                    pass
            self.assertIsNotNone(first.process.returncode)
            self.assertIsNotNone(second.process.returncode)

            def work(i):
                with pool.acquire(timeout=10) as vm:
                    self.assertEqual(vm.read("tag"), "initial")
                    vm.write("tag", str(i))
                    return vm.process.pid, vm.read("tag")

            with ThreadPoolExecutor(max_workers=4) as threads:
                runs = list(threads.map(work, range(8)))
                self.assertEqual([v for _, v in runs], list(map(str, range(8))))
                self.assertEqual(len(set(pid for pid, _ in runs)), 8)
        with self.assertRaises(RuntimeError), pool.acquire():
            pass
        self.assertEqual(len(os.listdir("/proc/self/fd")), baseline)

    def test_mcp_scope_and_handshake(self):
        def message(method, key, **params):
            return json.dumps(dict(jsonrpc="2.0", method=method, id=key, params=params))

        lines = [
            message("initialize", 1, protocolVersion="2025-11-25", capabilities={}),
            '{"jsonrpc":"2.0","method":"notifications/initialized"}',
            message("tools/list", "tools"),
            message("tools/call", 2, name="write", arguments={"path": "a", "data": "hello"}),
            message("tools/call", 3, name="read", arguments={"path": "a"}),
            message("tools/call", 4, name="restore", arguments={"name": "secret"}),
            message("tools/call", 5, name="exec", arguments={"cmd": "exit 12"}),
            message("tools/call", 6, name="read_many", arguments={"paths": ["a", "missing"]}),
            message("tools/call", 7, name="exec", arguments={
                "argv": ["sh", "-c", 'printf %s "$Y"; cat'], "stdin": "now", "env": {"Y": "ok"}}),
            message("tools/call", 8, name="exec", arguments={"cmd": "true", "op": "stop"}),
            message("tools/call", 9, name="exec", arguments={"cmd": "true", "argv": []}),
            message("tools/call", 10, name="exec", arguments={"cmd": "printf abc", "limit": 1}),
            message("tools/call", 11, name="write", arguments={"path": "a"}),
        ]
        data = subprocess.run([ROOT/"bloodbox", "mcp", "alpine"], cwd=ROOT, timeout=10,
            input="\n".join(lines)+"\n", text=True, capture_output=True, check=True)
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        self.assertEqual([x["id"] for x in replies], [1, "tools", *range(2, 12)])
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                         {"read", "write", "edit", "exec", "exec_many", "run_steps", "read_many", "original", "changes",
                          "find", "search", "patch", "apply", "mark", "rewind", "unmark", "trial",
                          "savepoint", "rollback", "release",
                          "connect", "connections", "stream", "disconnect",
                          "process_start", "processes", "process_io", "process_signal", "process_close",
                          "python", "javascript", "shell", "cell_close", "wait_port", "tcp",
                          "job_start", "job_poll", "job_stop", "jobs", "job_pause", "job_resume"})
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertGreater(json.loads(replies[2]["result"]["content"][0]["text"])["elapsed_us"], 0)
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"])["stdout"], "hello")
        self.assertEqual(replies[4]["error"]["code"], -32602)
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertTrue(replies[6]["result"]["isError"])
        group = json.loads(replies[6]["result"]["content"][0]["text"])
        self.assertIn("error", group["files"][1])
        self.assertEqual(group["files"][0]["stdout"], "hello")
        command = json.loads(replies[7]["result"]["content"][0]["text"])
        self.assertEqual(command["stdout"], "oknow")
        self.assertEqual(set(command), {"code", "stdout", "elapsed_us"})
        for i in [8, 9, 11]:
            self.assertEqual(replies[i]["error"]["code"], -32602)
        self.assertTrue(json.loads(replies[10]["result"]["content"][0]["text"])["stdout_truncated"])

    def test_bad_frames_and_pipelining(self):
        proc = subprocess.run([ROOT/"bloodbox", "serve", "alpine"], cwd=ROOT, timeout=10,
            input=b'{}\nnot json\n\xff\n' + b'x' * 1048577 + b'\n{"op":"ping"}\n{"op":"ping"}\n',
            stdout=subprocess.PIPE, check=True)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["ok"] for r in replies], [False] * 4 + [True, True])

    def test_no_fallback(self):
        proc = subprocess.run([ROOT/"bloodbox", "run", "missing", "printf hello"], cwd=ROOT,
                              capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(proc.stdout)

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "optional Python OCI image")
    def test_python_agent(self):
        with Box("python", memory=128) as box:
            box.write("maths.py", "def add(a,b): return a-b\n")
            cmd = "python -B -c 'from maths import add; assert add(2, 1) == 3'"
            self.assertNotEqual(box.exec(cmd)["code"], 0)
            box.edit("maths.py", "a-b", "a+b")
            box.checked("exec", cmd=cmd)
            box.checked("exec", cmd="""python -B -c '
from multiprocessing import Pool
with Pool(2) as workers:
    assert workers.map(abs, [-1, -2]) == [1, 2]
'""")
