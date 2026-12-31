"""Public Python API and launcher, tested on both real hypervisors."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
from pathlib import Path

from bloodbox import AsyncBox, Box, ROOT, __version__


class Portable(unittest.TestCase):
    def test_single_capture_across_clients(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                # First use in a generator-backed batch must protect the
                # whole batch, even when the first operation is a write.
                requests = [{"op": "write", "path": "x", "data": "ABCDEFGHIJ"},
                            {"op": "exec", "cmd": "cat x", "limit": 4, "capture": "tail"}]
                self.assertEqual(vm.batch(iter(requests))[1]["stdout"], "GHIJ")
                data = bytes(range(256))*128
                reply = vm.exec_bytes(["cat"], stdin=data, limit=7, capture="head_tail")
                self.assertEqual(reply["stdout"], data[:3]+data[-4:])
                self.assertEqual(reply["stdout_bytes"], 7)
                self.assertEqual(reply["stdout_total_bytes"], len(data))
                self.assertEqual(reply["stdout_split"], 3)
                self.assertTrue(reply["stdout_truncated"])
                self.assertFalse(vm.exec("rm x", capture="bad")["ok"])
                self.assertEqual(vm.read("x"), "ABCDEFGHIJ")

    def test_old_controller_refuses_before_submitting_batch(self):
        with Box() as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_capture_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                with self.assertRaises(NotImplementedError):
                    vm.batch(iter([{"op": "write", "path": "x", "data": "bad"},
                                   {"op": "exec", "cmd": "cat x", "capture": "tail"}]))
                wire.assert_called_once_with("info", {})
                with self.assertRaises(NotImplementedError):
                    vm.exec("touch x", capture="head_tail")
            self.assertTrue(vm.exec("test ! -e x")["ok"])

    def test_mixed_group_requires_native_support(self):
        steps = [dict(op="read", path="x")]
        with Box() as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_steps_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                with self.assertRaises(NotImplementedError):
                    vm.batch(iter([dict(op="write", path="x", data="bad"),
                                   dict(op="run_steps", steps=steps)]))
                wire.assert_called_once_with("info", {})
                with self.assertRaises(NotImplementedError):
                    vm.run_steps(steps)
            self.assertTrue(vm.exec("test ! -e x")["ok"])

    def test_trial_requires_native_support(self):
        with Box(checkpoints=True) as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_trial_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                with self.assertRaises(NotImplementedError):
                    vm.trial("touch x")
                wire.assert_called_once_with("info", {})
            self.assertTrue(vm.exec("test ! -e x")["ok"])

    def test_batch_with_ordered_group(self):
        with Box() as vm:
            replies = vm.batch([
                {"op": "write", "path": "x", "data": "original"},
                {"op": "exec_many", "commands": [{"cmd": "echo bad >x"}, {"argv": ["false"]}],
                 "atomic": True},
                {"op": "read", "path": "x"},
            ])
            self.assertTrue(replies[0]["ok"])
            self.assertFalse(replies[1]["ok"])
            self.assertTrue(replies[1]["rolled_back"])
            self.assertEqual(replies[2]["stdout"], "original")

    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS")
    def test_unsupported_does_not_send(self):
        with Box() as vm:
            for operation in (vm.pause, vm.resume, vm.diff, vm.export_changes):
                with self.subTest(operation=operation.__name__), self.assertRaises(NotImplementedError):
                    operation()
            with self.assertRaisesRegex(NotImplementedError, "remember"):
                vm.exec("true", remember=True)
            self.assertEqual(vm.exec("echo alive")["stdout"], "alive\n")

    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS")
    def test_linux_commands_say_so(self):
        for command in ("mcp", "doctor"):
            with self.subTest(command=command):
                p = subprocess.run([ROOT/"bloodbox", command, "alpine"], capture_output=True, text=True, timeout=5)
                self.assertEqual((p.stdout, p.returncode), ("", 2), p)
                self.assertIn("requires Linux", p.stderr)

    def test_ordered_exec_many(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                # Atomic groups have their own rollback point, even when the
                # macOS VM was opened without persistent checkpoint support.
                r = box.exec_many(["mkdir src", dict(cmd='printf "%s:" "$TAG"; cat >a',
                    env={"TAG": "one"}, cwd="src", stdin="hello"), ["cat", "src/a"]])
                self.assertTrue(r["ok"], r)
                self.assertEqual([x["stdout"] for x in r["results"]], ["", "one:", "hello"])
                self.assertFalse(r["rolled_back"])
                r = box.exec_many(["printf changed >src/a", "exit 17", "rm src/a"])
                self.assertEqual([x["code"] for x in r["results"]], [0, 17])
                self.assertEqual(r["code"], 17)
                self.assertTrue(r["rolled_back"])
                self.assertEqual(box.read("src/a"), "hello")
                r = box.exec_many([dict(argv=["cat"], stdin=b"\0\xff"), "rm src/a"],
                                  base64=True, dry_run=True)
                self.assertTrue(r["ok"] and r["rolled_back"], r)
                self.assertEqual(base64.b64decode(r["results"][0]["stdout"]), b"\0\xff")
                self.assertEqual(box.read("src/a"), "hello")
                r = box.exec_many(["exit 7", "printf 0123456789", "printf kept >src/a"],
                                  atomic=False, stop_on_error=False, capture="head_tail", limit=4)
                self.assertEqual(r["code"], 7)
                self.assertEqual(r["results"][1]["stdout"], "0189")
                self.assertTrue(r["results"][1]["stdout_truncated"])
                self.assertEqual(box.read("src/a"), "kept")
                r = box.exec_many(["printf bad >src/a", "sleep 3", "rm src/a"], timeout_ms=150)
                self.assertTrue(r["timed_out"] and r["rolled_back"], r)
                self.assertEqual(r["code"], 124)
                self.assertEqual(box.read("src/a"), "kept")

    def test_group_inside_checkpoint(self):
        with Box(checkpoints=True) as vm:
            vm.write("state", "base")
            vm.mark()
            vm.exec_many(["printf committed >state"])
            attempt = vm.exec_many(["printf invalid >state", "false"])
            self.assertTrue(attempt["rolled_back"], attempt)
            self.assertEqual(vm.read("state"), "committed")
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.read("state"), "base")

    def test_grouped_and_atomic(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as box:
                box.write("a", "start")
                box.write("b", b"\x00\xff")
                self.assertEqual(box.read_many(["b", "a"], binary=True), {"a": b"start", "b": b"\x00\xff"})
                with self.assertRaises(ValueError):
                    box.read_many(["a"], limit=1)
                calls = [{"op": "edit", "path": "a", "old": "start", "data": "changed"},
                         {"op": "read_many", "paths": ["a", "absent"]}]
                changed, bad = box.batch(calls, atomic=True)
                self.assertTrue(changed["ok"], changed)
                self.assertFalse(bad["ok"], bad)
                self.assertEqual(bad["files"][0]["stdout"], "changed")
                self.assertIn("error", bad["files"][1])
                self.assertEqual(box.read("a"), "start")
                calls[1]["paths"].pop()
                self.assertTrue(all(r["ok"] for r in box.batch(calls, atomic=True)))
                self.assertEqual(box.read("a"), "changed")

    def test_live_checkpoints(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as box:
                name = "portable-" + uuid.uuid4().hex
                box.write("base", "a")
                box.snapshot(name)
                try:
                    box.write("base", "b")
                    with box.fork() as child:
                        self.assertEqual(child.read("base"), "b")
                        child.write("base", "c")
                        self.assertEqual(box.read("base"), "b")
                        box.restore(name)
                        self.assertEqual(box.read("base"), "a")
                        self.assertEqual(child.read("base"), "c")
                    branch = Box(image, snapshot=name, checkpoints=True)
                    branch.info()
                finally:
                    box.delete(name)
                with branch:
                    self.assertEqual(branch.read("base"), "a")
                    branch.mark()
                    branch.write("base", "other")
                    branch.rewind()
                    branch.unmark()
                    self.assertEqual(branch.read("base"), "a")
                    branch.trim()

    def test_native_trials(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as vm:
                vm.write("total", "10")
                vm.mark()
                vm.write("total", "11")
                for code in (0, 7):
                    r = vm.trial(f"echo 12 >total; cat total; exit {code}")
                    self.assertEqual((r["ok"], r["code"], r["stdout"]), (not code, code, "12\n"), r)
                    self.assertGreaterEqual(r["rewind_us"], 0)
                    self.assertEqual(vm.read("total"), "11")
                r = vm.trial("rm total; sleep 6", timeout_ms=100)
                self.assertTrue(r["timed_out"] and not r["ok"], r)
                self.assertGreaterEqual(r["rewind_us"], 0)
                self.assertEqual(vm.read("total"), "11")
                r = vm.trial(["cat"], stdin=b"hello", limit=3, capture="tail")
                self.assertEqual(r["stdout"], "llo")
                vm.rewind()
                self.assertEqual(vm.read("total"), "10")

    def test_private_templates(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image):
                self._private_templates(image)

    def _private_templates(self, image):
        with Box(image, checkpoints=True) as source:
            source.write("tag", "seed")
            with source.popen("printf 'keep\\n'; touch ready; cat") as p:
                source.checked("exec", cmd="until test -e ready; do sleep 0.01; done")
                seed = source.template()
                self.addCleanup(seed.close)
                source.write("tag", "changed")
                self.assertEqual(p.communicate(b"parent").stdout, b"keep\nparent")
                handle = p.id
        with seed:
            with seed.pool(2, probe="printf probe >tag") as pool:
                with pool.acquire() as child:
                    self.assertEqual(child.read("tag"), "seed")
                    with child.attach_process(handle) as p:
                        self.assertEqual(p.communicate(b"copied").stdout, b"keep\ncopied")
            with seed.rollouts(2) as group:
                trials = group.map([f"cat tag; echo {i} >tag; cat tag" for i in range(10)])
                self.assertEqual([r["stdout"] for r in trials], [f"seed{i}\n" for i in range(10)])
                outcome = group.steps([dict(op="write", path="tag", data="test"),
                                       dict(op="read", path="tag")])
                self.assertEqual(outcome.replies[-1]["stdout"], "test")
                self.assertGreaterEqual(outcome.rewind_us, 0)
                self.assertEqual(group.run("cat tag")["stdout"], "seed")
            branch = seed.branch()
            self.addCleanup(branch.close)
        with branch:
            self.assertEqual(branch.read("tag"), "seed")
            with branch.attach_process(handle) as p:
                self.assertEqual(p.communicate(b"child").stdout, b"keep\nchild")
            branch.rewind()
            with branch.fork() as nested, nested.attach_process(handle) as saved:
                self.assertEqual(saved.communicate(b"other").stdout, b"keep\nother")

    @unittest.skipUnless(sys.platform == "darwin", "the branch starts before its template on macOS")
    def test_failed_fork(self):
        started = []

        def start(*args, _real=subprocess.Popen, **options):
            started.append(_real(*args, **options))
            return started[-1]

        with Box(checkpoints=True) as vm:
            vm.write("token", "kept")
            real = vm.template

            def late():
                started[-1].kill()
                started[-1].wait()
                return real()

            with patch("bloodbox.subprocess.Popen", start):
                with patch.object(vm, "template", side_effect=ZeroDivisionError), self.assertRaises(ZeroDivisionError):
                    vm.fork()
                with patch.object(vm, "template", late), self.assertRaisesRegex(RuntimeError, "status -9"):
                    vm.fork()
            self.assertEqual(started[0].returncode, 0)
            self.assertEqual(started[1].returncode, -9)
            with vm.fork() as child:
                self.assertEqual(child.read("token"), "kept")

    @unittest.skipUnless(sys.platform == "darwin", "a process waits for the next fork on macOS")
    def test_next_fork_has_started(self):
        started = []

        def start(*args, _real=subprocess.Popen, **options):
            started.append(_real(*args, **options))
            return started[-1]

        with patch("bloodbox.subprocess.Popen", start), Box(checkpoints=True) as vm:
            self.assertEqual(len(started), 1)
            for turn in range(3):
                vm.write("turn", str(turn))
                with vm.fork() as child:
                    self.assertIs(child.process, started[turn + 1])
                    self.assertEqual(child.read("turn"), str(turn))
                self.assertEqual(len(started), turn + 3)
                self.assertIsNone(started[-1].poll())
            started[-1].kill() # and nobody has noticed yet
            with vm.fork() as child:
                self.assertIsNot(child.process, started[4])
                self.assertEqual(child.read("turn"), "2")
            vm.fork().close()  # the last process that started is the waiting one again
            with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, BLOODBOX_HOME=home):
                stale = started[-1]
                with vm.fork() as child:
                    self.assertIsNot(child.process, stale)
                    self.assertEqual(child.read("turn"), "2")
                self.assertIsNotNone(stale.wait(10))
            with patch("sdk.darwin.SPARE_SECONDS", .01), vm.fork():
                self.assertIsNotNone(started[-1].wait(10))
            with vm.fork() as child:
                self.assertEqual(child.read("turn"), "2")
        self.assertTrue(all(p.returncode is not None for p in started))

    @unittest.skipUnless(sys.platform == "darwin", "the native controller closes what it inherits")
    def test_nothing_is_inherited(self):
        with tempfile.NamedTemporaryFile() as secret, Box(checkpoints=True) as vm:
            os.set_inheritable(secret.fileno(), True)
            with vm.fork() as child:
                controller = str(child.process.pid)
                helper = subprocess.run(["pgrep", "-P", controller], capture_output=True, text=True, check=True).stdout.strip()
                files = subprocess.run(["lsof", "-p", controller + "," + helper], capture_output=True, text=True).stdout
                self.assertRegex(files, r"alpine\.img|disk\.img")  # a named snapshot is another link to it
                self.assertNotIn(os.path.basename(secret.name), files)

    def test_attempt(self):
        with Box(checkpoints=True) as box:
            box.write("x", "stable")
            with box.attempt():
                box.edit("x", "stable", "broken")
                with self.assertRaises(ValueError):
                    box.unmark()
            self.assertEqual(box.read("x"), "stable")
            with self.assertRaisesRegex(RuntimeError, "tests failed"):
                with box.attempt() as experiment:
                    box.write("x", "change")
                    experiment.commit()
                    raise RuntimeError("tests failed")
            self.assertEqual(box.read("x"), "stable")
            with box.attempt() as experiment:
                box.write("x", "passing")
                experiment.commit()
            self.assertEqual(box.read("x"), "passing")

    def test_control(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                self.assertEqual(box.exec("id -u")["stdout"], "1000\n")
                self.assertTrue(box.checked("ping")["ok"])
                self.assertIsInstance(json.loads(box.checked("info")["stdout"]), dict)
                box.checked("exec", cmd="mkdir demo")
                r = box.exec(["sh", "-c", 'printf %s "$Y"; cat; pwd >&2'],
                             cwd="demo", env={"Y": "🚀"}, stdin=b"\0\1\xff", base64=True)
                self.assertTrue(r["ok"], r)
                self.assertEqual(base64.b64decode(r["stdout"]), "🚀".encode() + b"\0\1\xff")
                self.assertEqual(base64.b64decode(r["stderr"]), b"/workspace/demo\n")
                self.assertFalse(box.exec("exit 7")["ok"])
                self.assertEqual(box.exec(["no-such-program-bloodbox"])["code"], 127)
                with self.assertRaises(RuntimeError):
                    box.checked("exec", cmd="exit 9")
                r = box.exec("sleep 20", timeout_ms=100)
                self.assertTrue(r["timed_out"], r)
                box.write("file", "abc")
                box.edit("file", "bc", "xyz")
                box.write("bin", bytes(range(256)) * 20)
                self.assertEqual(box.read("bin", binary=True), bytes(range(256)) * 20)
                self.assertEqual(box.read_many(["file", "bin"], binary=True)["file"], b"axyz")
                self.assertEqual(box.read("file", offset=2), "yz")
                with self.assertRaises(ValueError):
                    box.read("file", limit=1)
                replies = box.batch([{"op": "exec", "cmd": "exit 5"}, {"op": "read", "path": "file"}])
                self.assertFalse(replies[0]["ok"])
                self.assertEqual(replies[1]["stdout"], "axyz")
            self.assertIsNotNone(box.process.returncode)

    def test_launcher(self):
        arch = "macos/arm64" if sys.platform == "darwin" else "linux/x86_64"
        version = subprocess.check_output([ROOT/"bloodbox", "--version"], text=True, timeout=5)
        self.assertEqual(version.strip(), f"bloodbox {__version__} {arch}")
        self.assertIn(f'version: "{__version__}"', (ROOT/"host/package.blood").read_text())
        self.assertIn(f'#define VERSION "{__version__}"', (ROOT/"macos/src/main.c").read_text())
        p = subprocess.run([ROOT/"bloodbox", "run", "alpine", "printf ready; exit 7"],
                           capture_output=True, timeout=30)
        self.assertEqual((p.stdout, p.returncode), (b"ready", 7), p)

    @unittest.skipUnless(sys.platform == "darwin", "native macOS disk and snapshot")
    def test_mac_storage(self):
        with self.assertRaises(ValueError):
            Box(checkpoints=True, disk="not-created")
        for image in ("alpine", "ubuntu"):
            with Box(image, snapshot=True) as vm:
                self.assertEqual(vm.exec("pwd")["stdout"], "/workspace\n")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "scratch.img"
            with Box(disk=path, cpus=2) as vm:
                vm.write("a", "saved")
                denied = vm.exec_many(["rm a"])
                self.assertFalse(denied["ok"])
                self.assertNotIn("results", denied)
                self.assertTrue(vm.exec_many(["cat a"], atomic=False)["ok"])
            with Box(disk=path, cpus=2) as vm:
                self.assertEqual(vm.read("a"), "saved")


class PortableAsync(unittest.IsolatedAsyncioTestCase):
    async def test_native_templates(self):
        async with AsyncBox(checkpoints=True) as source:
            await source.write("tag", "0")
            seed = await source.template()
        async with seed:
            async with await seed.pool(2, probe="rm tag") as pool:
                async with pool.acquire() as vm:
                    r = await vm.trial("cat tag; rm tag")
                    self.assertEqual((r["stdout"], await vm.read("tag")), ("0", "0"))
            async with await seed.rollouts(2) as group:
                results = await group.map(["cat tag; rm tag"] * 8)
                self.assertEqual([r["stdout"] for r in results], ["0"] * 8)

    async def test_group(self):
        async with AsyncBox() as vm:
            reply = await vm.exec_many(["printf one >out", ["cat", "out"]])
            self.assertEqual(reply["results"][1]["stdout"], "one")
            failed = await vm.exec_many(["rm out", "false"])
            self.assertTrue(failed["rolled_back"], failed)
            self.assertEqual(await vm.read("out"), "one")
