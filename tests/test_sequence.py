"""Checked single-entry plans with separate process trees and one deadline."""
import base64
import json
import subprocess
import unittest
import uuid

from bloodbox import AsyncBox, Box, ROOT, Volume


class Sequence(unittest.TestCase):
    def exercise(self, vm):
        steps = ['export TOKEN=inside; mkdir src; printf %s "$$"',
                 dict(cmd='printf "%s:%s" "$TOKEN" "$PWD"; cat >file',
                      env={"TOKEN":"🩸"}, cwd="src", stdin="the text"),
                 ["cat", "src/file"], 'test -z "$TOKEN" && printf %s "$$"']
        r = vm.exec_many(steps)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["rolled_back"])
        rows = r["results"]
        self.assertEqual(len(rows), len(steps))
        self.assertNotEqual(int(rows[0]["stdout"]), int(rows[-1]["stdout"]))
        self.assertEqual(rows[1]["stdout"], "🩸:/workspace/src")
        self.assertEqual(rows[2]["stdout"], "the text")
        self.assertEqual(vm.read("src/file"), "the text")
        for row in rows:
            self.assertTrue(row["ok"] and not row["timed_out"])
            self.assertEqual(row["stdout_bytes"], len(row["stdout"].encode()))
        vm.mark()
        vm.write("src/file", "current")
        r = vm.exec_many(["printf changed >src/file", "cat src/file", "exit 42", "touch other"])
        self.assertEqual(r["code"], 42)
        self.assertEqual([x["code"] for x in r["results"]], [0,0,42])
        self.assertTrue(r["rolled_back"])
        self.assertGreater(r["rewind_us"], 0)
        self.assertEqual(r["results"][1]["stdout"], "changed")
        self.assertEqual(vm.read("src/file"), "current")
        vm.checked("exec", cmd="test ! -e other")
        preview = vm.exec_many(["printf preview >src/file", "cat src/file"], dry_run=True)
        self.assertTrue(preview["ok"] and preview["rolled_back"])
        self.assertEqual(preview["results"][1]["stdout"], "preview")
        self.assertEqual(vm.read("src/file"), "current")
        r = vm.exec_many(["exit 12", "printf final >src/file", "exit 7", "cat src/file"],
                         atomic=False, stop_on_error=False)
        self.assertEqual(r["code"], 12)
        self.assertEqual([x["code"] for x in r["results"]], [12,0,7,0])
        self.assertFalse(r["rolled_back"])
        self.assertEqual(vm.read("src/file"), "final")
        vm.rewind()
        vm.unmark()
        self.assertEqual(vm.read("src/file"), "the text")

    def test_fresh_commands(self):
        with Box() as vm:
            self.exercise(vm)

    @unittest.skipUnless((ROOT/"build/kernels/ubuntu/initrd").is_file(), "make compat")
    def test_distribution_kernel(self):
        with Box("ubuntu", kernel="ubuntu", cpus=4, transport="pipe") as vm:
            self.exercise(vm)
            self.binary(vm)

    def binary(self, vm):
        blob = bytes(range(256)) * 500
        steps = [dict(argv=["cat"], stdin=blob), dict(cmd="cat >&2", stdin=blob[::-1])]
        for mode, expected in (("head", lambda b:b[:1003]), ("tail", lambda b:b[-1003:]),
                               ("head_tail", lambda b:b[:501]+b[-502:])):
            response = vm.exec_many(steps, base64=True, capture=mode, limit=1003, atomic=False)
            self.assertTrue(response["ok"], response)
            for row, key, data in zip(response["results"], ("stdout","stderr"), (blob,blob[::-1])):
                self.assertEqual(base64.b64decode(row[key], validate=True), expected(data))
                self.assertEqual(row[key+"_total_bytes"], len(blob))
                self.assertTrue(row[key+"_truncated"])
                self.assertEqual(row.get(key+"_split"), 501 if mode == "head_tail" else None)
        # Both reply segments reach the bound concurrently. The final header
        # and final stderr bytes must fit exactly, including on virtio.
        r = vm.exec_many(["head -c 32768 /dev/zero; head -c 32768 /dev/zero >&2"]*8,
                         limit=262144, atomic=False)
        self.assertTrue(r["ok"])
        self.assertEqual(r["stream_limit"], 32768-40)
        for row in r["results"]:
            self.assertEqual(row["stdout"], "\0" * (32768-40))
            self.assertEqual(row["stderr"], row["stdout"])
            self.assertTrue(row["stdout_truncated"] and row["stderr_truncated"])

    def test_buffers_and_count(self):
        with Box() as vm:
            self.binary(vm)
            steps = [f"printf {i}; printf e{i} >&2" for i in range(128)]
            r = vm.exec_many(steps)
            self.assertEqual(r["stream_limit"], 2008)
            self.assertEqual([(x["stdout"],x["stderr"]) for x in r["results"]],
                             [(str(i),f"e{i}") for i in range(128)])
            for group in ([], steps+["echo invalid"], ["first", {"argv":"not-a-list"}],
                          [{"cmd":"echo hi", "op":"stop"}]):
                with self.assertRaises(ValueError):
                    vm.exec_many(group)
            with self.assertRaises(ValueError):
                vm.exec_many(["true"], dry_run=True, atomic=False)

    def test_validate_all_before_mutating(self):
        with Box() as vm:
            for mistake in (dict(cmd="x",argv=["true"]), dict(cmd="a\0b"), dict(argv=[""]),
                            dict(cmd="sh",env={"A=B":"bad"}),dict(cmd="cd",cwd="../tmp"),
                            dict(cmd="cat",stdin="x"*262144),dict(cmd="x"*65536),
                            dict(cmd="cat",stdin="!?",stdin_base64=True)):
                r = vm.call("exec_many", commands=[dict(cmd="touch wrong"), mistake], atomic=False)
                self.assertFalse(r["ok"])
                self.assertNotIn("results", r)
            vm.checked("exec", cmd="test ! -e wrong")
            r = vm.exec_many([["missing-command"], "exit 124", "printf hi"], stop_on_error=False,
                             limit=3, capture="head_tail")
            self.assertTrue(r["rolled_back"])
            self.assertEqual([x["code"] for x in r["results"]], [127,124,0])
            self.assertTrue(r["results"][0]["stderr_truncated"])
            self.assertFalse(r["timed_out"])
            self.assertEqual(r["results"][2]["stdout"], "hi")

    def test_deadline_and_process_cleanup(self):
        with Box() as vm, vm.start_job("printf ready; exec sleep 60") as job:
            self.assertTrue(job.poll(wait_ms=25)["running"])
            vm.write("x", "base")
            r = vm.exec_many(["printf 1 >x; sleep .1", "printf started; sleep 40", "echo late"],
                             stop_on_error=False, timeout_ms=300)
            self.assertEqual(r["code"], 124)
            self.assertTrue(r["timed_out"] and r["rolled_back"])
            self.assertEqual(len(r["results"]), 2)
            self.assertTrue(r["results"][1]["timed_out"])
            self.assertEqual(r["results"][1]["stdout"], "started")
            self.assertEqual(vm.read("x"), "base")
            r = vm.exec_many(["(sleep .06; touch late) &", "sleep .18; test ! -e late"],
                             atomic=False)
            self.assertTrue(r["ok"], r)
            self.assertTrue(job.poll()["running"])
            self.assertEqual(job.poll()["stdout"], "ready")

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "make storage")
    def test_restore_live_process_and_disk(self):
        drive = Volume.create("commands-" + uuid.uuid4().hex, size_mib=64)
        self.addCleanup(drive.delete)
        with Box(volume=drive) as vm, vm.popen("printf ready; exec sleep 60") as proc:
            self.assertEqual(proc.io(wait_ms=1000).stdout, b"ready")
            pid = vm.processes()[0]["pid"]
            r = vm.exec_many([f"kill {pid}; printf bad >/data/file", "sleep .05", "exit 3"])
            self.assertTrue(r["rolled_back"])
            self.assertIsNone(proc.io(wait_ms=5).code)
            vm.checked("exec", cmd="test ! -e /data/file")

    def test_mcp_keeps_atomic_control(self):
        def call(name, **args):
            return dict(method="tools/call", params={"name":name, "arguments":args})
        steps = [dict(cmd="echo mutated >x"), dict(argv=["cat","x"]), dict(cmd="exit 9")]
        calls = [dict(method="initialize",params={}),dict(method="tools/list"),
                 call("exec_many",commands=steps,atomic=False),
                 call("exec_many",commands=[dict(cmd="true",op="stop")]),
                 call("exec_many",commands=[dict(cmd="true",timeout_ms=100)]),
                 call("exec_many",commands=steps),call("read",path="x")]
        response = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=30, check=True,
            input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n" for i,q in enumerate(calls)),
            capture_output=True,text=True)
        replies = [json.loads(r) for r in response.stdout.splitlines()]
        self.assertIn("exec_many", {tool["name"] for tool in replies[1]["result"]["tools"]})
        for i in (2,3,4):
            self.assertEqual(replies[i]["error"]["code"], -32602)
        r = json.loads(replies[5]["result"]["content"][0]["text"])
        self.assertTrue(r["rolled_back"])
        self.assertEqual(r["results"][1]["stdout"], "mutated\n")
        self.assertNotIn("stderr", r["results"][1])
        self.assertTrue(replies[6]["result"]["isError"])


class AsyncSequence(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_groups(self):
        async with AsyncBox() as vm:
            reply = await vm.exec_many(["printf x >a", ["cat","a"]])
            self.assertEqual(reply["results"][1]["stdout"], "x")
            batch = await vm.batch([dict(op="exec_many", commands=[dict(cmd="printf y >a")]),
                                    dict(op="exec",cmd="cat a; exit 2")],atomic=True)
            self.assertTrue(batch[0]["ok"])
            self.assertEqual(batch[1]["stdout"], "y")
            self.assertEqual(await vm.read("a"), "x")
