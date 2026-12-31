"""An actual resident shell, including stateful builtins, quoting and descriptors."""
import asyncio
import base64
import json
import subprocess
import unittest

from bloodbox import Box, AsyncBox, ROOT


class ShellTests(unittest.TestCase):
    def test_exit_during_handoff_cannot_acknowledge_unread_input(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                for forked in (False, True):
                    # The old shell is still alive and its socket can accept
                    # input while the exit trap is waiting for its child.
                    pid = int(vm.shell('trap "sleep .15; exit 0" TERM; echo $$')["stdout"])
                    vm.checked("exec", cmd=f"kill -TERM {pid}; sleep .01")
                    r = vm.shell("echo x > ran", forked=forked)
                    self.assertEqual((r["ok"], r["code"], r["running"]), (False, 125, False), r)
                    self.assertIn("not evaluated", r["stderr"])
                    self.assertTrue(vm.exec("test ! -e ran")["ok"])
                    self.assertTrue(vm.shell("exit 0")["ok"])

    def test_dead_before_delivery_is_never_an_exit_zero(self):
        for image in ("alpine", "ubuntu"):
            for cpus in (1, 4):
                if cpus > 1 and not (ROOT/"build/vmlinux-smp").is_file():
                    continue
                with self.subTest(image=image, cpus=cpus), Box(image, cpus=cpus) as vm:
                    for forked in (False, True):
                        pid = int(vm.shell('trap "exit 0" TERM; echo $$')["stdout"])
                        vm.checked("exec", cmd=f"""kill -TERM {pid}
while test -e /proc/{pid}/stat; do
    read p comm state rest </proc/{pid}/stat || break
    test "$state" != Z || break
    sleep .01
done""")
                        failed = vm.shell("touch unintended", forked=forked)
                        self.assertEqual((failed["ok"], failed["code"], failed["running"]),
                                         (False, 125, False), failed)
                        self.assertIn("not evaluated", failed["stderr"])
                        self.assertTrue(vm.shell("test ! -e unintended")["ok"])
                        self.assertTrue(vm.shell("exit 0")["ok"])

    def test_drain_is_bounded_even_with_continuous_output(self):
        cpus = 4 if (ROOT/"build/vmlinux-smp").is_file() else 1
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, cpus=cpus) as vm:
                with vm.popen("cat") as other:
                    for how in ("head", "tail", "head_tail"):
                        r = vm.shell("yes & yes >&2 & sleep .05", limit=8, capture=how, timeout_ms=1500)
                        self.assertTrue(r["ok"] and r["running"], r)
                        for k in ("stdout", "stderr"):
                            self.assertEqual(len(r[k]), 8)
                            self.assertTrue(r[k+"_truncated"])
                        vm.cell_close()
                    self.assertEqual(other.communicate(b"alive").stdout, b"alive")
                # A killed process stays a zombie until init collects it a moment later.
                alive = 'for p in $(pidof yes); do grep -q "^State:.Z" /proc/$p/status || [ ! -d /proc/$p ] || echo $p; done'
                self.assertEqual(vm.exec(alive)["stdout"], "")

    def test_state_and_boundaries(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                r = vm.shell("export NAME='two words'\nf() { printf '%s' \"$NAME\"; }\n"
                             "mkdir sub && cd sub && pwd\necho $$")
                self.assertTrue(r["ok"], r)
                self.assertTrue(r["running"])
                wd, pid = r["stdout"].splitlines()
                self.assertEqual(wd, "/workspace/sub")
                self.assertEqual(vm.shell("f; echo $$")["stdout"], "two words"+pid+"\n")
                # A normal exec and a resident interpreter have separate state.
                self.assertEqual(vm.exec('pwd; test -z "$NAME"')["stdout"], "/workspace\n")
                self.assertEqual(vm.shell("echo '$NAME'\nfalse")["code"], 1)
                self.assertEqual(vm.shell("return 232")["code"], 232)
                self.assertFalse(vm.shell("echo before\0echo after")["ok"])
                self.assertTrue(vm.shell("true")["running"])
                self.assertFalse(vm.python("print(1)")["ok"])
                source = "cat <<'EOF'\nline one\n$NAME ' & ? * |\nEOF\nprintf done\n#"
                large = vm.shell(source.ljust(262144))
                self.assertEqual(large["stdout"], "line one\n$NAME ' & ? * |\ndone", large)
                result = vm.shell("printf begin; head -c 700000 /dev/zero; printf end; echo note >&2",
                                  capture="head_tail", limit=10, base64=True)
                self.assertEqual(base64.b64decode(result["stdout"]), b"begin\0\0end")
                self.assertEqual(result["stdout_total_bytes"], 700008)
                self.assertEqual(base64.b64decode(result["stderr"]), b"note\n")
                for code in (0, 9, 255):
                    r = vm.shell(f"exit {code}")
                    self.assertFalse(r["running"], r)
                    self.assertEqual(r["code"], code)
                self.assertEqual(vm.shell("pwd")["stdout"], "/workspace\n")
                vm.cell_close()

    def test_rewind_deadline_and_fork(self):
        with Box() as vm:
            vm.shell("n=14; printf start > file")
            with vm.template(warmup="n=22; echo new >file", warmup_op="shell") as seed:
                with seed.branch() as branch:
                    self.assertEqual(branch.shell("echo $n; cat file")["stdout"], "14\nstart")
                    branch.shell("n=100")
                    res = branch.shell("sleep 60 & wait", timeout_ms=100)
                    self.assertTrue(res["timed_out"], res)
                    self.assertFalse(res["running"])
                    self.assertTrue(branch.exec("! pidof sleep")["ok"])
                    self.assertEqual(branch.shell('echo "${n-missing}"')["stdout"], "missing\n")
                    branch.rewind()
                    self.assertEqual(branch.shell("echo $n")["stdout"], "14\n")
            self.assertEqual(vm.read("file"), "start")
            results = vm.batch([dict(op="shell", source="n=500"),
                                dict(op="shell", source="false")], atomic=True)
            self.assertFalse(results[-1]["ok"])
            self.assertEqual(vm.shell("echo $n")["stdout"], "14\n")

    def test_exec_replacement_drains_and_waits_for_real_exit(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                r = vm.shell("exec sh -c 'head -c 310000 /dev/zero; echo end; echo err >&2; exit 21'",
                             limit=4, capture="tail")
                self.assertEqual((r["code"], r["stdout"], r["stderr"]), (21, "end\n", "err\n"))
                self.assertEqual(r["stdout_total_bytes"], 310004)
                self.assertFalse(r["running"])
                self.assertTrue(vm.shell("exec true")["ok"])
                r = vm.shell("exec sleep 30", timeout_ms=65)
                self.assertTrue(r["timed_out"])
                self.assertEqual(r["code"], 124)
                self.assertTrue(vm.exec("! pidof sleep")["ok"])

    def test_async_and_mcp(self):
        async def state():
            async with AsyncBox() as vm:
                self.assertTrue((await vm.shell("x=12"))["ok"])
                self.assertEqual((await vm.shell("echo $((x+x))"))["stdout"], "24\n")
        asyncio.run(state())
        calls = [{"jsonrpc":"2.0", "id":0, "method":"initialize"}]
        for i, args in enumerate([{"source":"value=complete"}, {"source":"echo $value"},
                                  {"cmd":"echo invalid"}], start=1):
            calls.append(dict(jsonrpc="2.0", id=i, method="tools/call",
                              params={"name":"shell", "arguments":args}))
        data = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=15, text=True,
                              input="".join(json.dumps(s)+"\n" for s in calls),
                              capture_output=True, check=True)
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["stdout"], "complete\n")
        self.assertEqual(replies[3]["error"]["code"], -32602)
