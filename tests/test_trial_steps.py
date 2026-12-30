"""Rollback of mixed agent evaluations on Linux and Apple silicon."""
import base64
import sys
import unittest
from unittest.mock import patch

from bloodbox import Box, AsyncBox, ToolError


def plan(i):
    return [
        {"op":"read", "path":"result"},
        {"op":"write", "path":"value", "data":str(i)},
        {"op":"shell", "source":'read -r k < value; n=$((n + k)); printf %s "$n" > result'},
        {"op":"read", "path":"result"},
    ]


def seed_for(image):
    with Box(image, checkpoints=True) as vm:
        vm.write("result", "original")
        vm.checked("shell", source="n=7000")
        return vm.template(storage="file")


class TrialSteps(unittest.TestCase):
    def test_isolated_ordered_trials(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), seed_for(image) as seed:
                with seed.rollouts(2, language="steps", warmup=plan(100)) as pool:
                    rows = pool.map(plan(i) for i in range(24))
                    for i, row in enumerate(rows):
                        self.assertTrue(row["ok"] and row["rolled_back"], row)
                        self.assertGreaterEqual(row["rewind_us"], 0)
                        self.assertEqual([x["stdout"] for x in row["results"]],
                                         ["original", "", "", str(7000+i)])
                    failed = plan(2) + [dict(op="exec", cmd="exit 9"), dict(op="read", path="result")]
                    for stop in (True, False):
                        row = pool.run(failed, stop_on_error=stop)
                        self.assertEqual((row["ok"], row["code"], row["rolled_back"]), (False, 9, True))
                        self.assertEqual(len(row["results"]), 5 if stop else 6)
                    for _ in range(3):
                        row = pool.run('test "$n" = 7000 && test ! -f value', language="shell")
                        self.assertTrue(row["ok"])
                    binary = b"\x00\xfe\x01"
                    row = pool.run([dict(op="write", path="value", data=binary),
                                    dict(op="exec", argv=["cat", "value"])], base64=True)
                    self.assertEqual(base64.b64decode(row["results"][1]["stdout"]), binary)
                    self.assertTrue(row["rolled_back"])
                with seed.branch() as vm:
                    self.assertTrue(vm.exec("test ! -e value")["ok"])

    def test_standalone_preserves_public_mark(self):
        with Box(checkpoints=True) as vm:
            vm.write("file", "base")
            vm.mark()
            vm.write("file", "inside")
            steps = [dict(op="write", path="file", data="trial"), dict(op="read", path="file")]
            for trial in (steps, [*steps, dict(op="exec", cmd="exit 41")]):
                r = vm.trial(trial, language="steps")
                self.assertTrue(r["rolled_back"])
                self.assertEqual(r["results"][1]["stdout"], "trial")
                self.assertEqual(vm.read("file"), "inside")
            vm.rewind()
            self.assertEqual(vm.read("file"), "base")
            for opts in (dict(atomic=False), dict(to_mark=True), dict(dry_run=False),
                         dict(stop_on_error=1), dict(base64=1), dict(env={"k":"v"})):
                with self.assertRaises(ValueError):
                    vm.trial(steps, language="steps", **opts)

    @unittest.skipUnless(sys.platform == "linux", "Linux worker wire protocol")
    def test_refuse_missing_or_owned_mark(self):
        for transport in ("pipe", "shared"):
            with self.subTest(transport=transport), Box(transport=transport) as vm:
                step = [dict(op="write", path="prefix", data="candidate")]
                def worker(**opts):
                    return vm.call("trial", language="steps", steps=step, to_mark=True, **opts)
                self.assertFalse(worker()["ok"])
                with vm.attempt():
                    with self.assertRaises(ValueError):
                        worker()
                vm.mark()
                self.assertFalse(vm.call("run_steps", steps=step, to_mark=True)["ok"])
                self.assertFalse(worker(atomic=False)["ok"])
                self.assertFalse(worker(cmd="true")["ok"])
                self.assertTrue(vm.exec("test ! -e prefix")["ok"])
                for _ in range(2):
                    row = worker()
                    self.assertTrue(row["ok"] and row["rolled_back"], row)
                    self.assertTrue(vm.exec("test ! -e prefix")["ok"])

    @unittest.skipUnless(sys.platform == "linux", "Linux worker wire protocol")
    def test_worker_must_confirm_rollback_before_reuse(self):
        with seed_for("alpine") as seed, seed.rollouts(1, language="steps") as pool:
            victim = pool._idle[0]
            with patch.object(victim, "call", return_value={"ok":True, "rewind_us":1}):
                with self.assertRaises(ToolError):
                    pool.run(plan(1))
            self.assertIsNotNone(victim.process.poll())
            self.assertEqual(pool.run(plan(7))["results"][-1]["stdout"], "7007")


class AsyncSteps(unittest.IsolatedAsyncioTestCase):
    async def test_async_trial(self):
        steps = [dict(op="write", path="token", data="yes"), dict(op="read", path="token")]
        async with AsyncBox(checkpoints=True) as vm:
            self.assertTrue((await vm.trial(steps, language="steps"))["rolled_back"])
            self.assertTrue((await vm.exec("test ! -e token"))["ok"])
            seed = await vm.template(storage="file")
        async with seed, await seed.rollouts(2, language="steps") as pool:
            for result in await pool.map([steps]*8):
                self.assertEqual(result["results"][-1]["stdout"], "yes")
                self.assertTrue(result["rolled_back"])
