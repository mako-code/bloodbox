"""Interpreter state, files and running jobs across both hypervisors."""
import os
import sys
import unittest
from unittest.mock import patch

from bloodbox import Box, ROOT


def has_image(image):
    if sys.platform == "darwin":
        return os.environ.get("BLOODBOX_TEST_LARGE") == "1"
    return (ROOT/"build"/(image + ".sqfs")).is_file()


class PortableCells(unittest.TestCase):
    def test_refuse_old_controller_before_prefix(self):
        with Box(checkpoints=True) as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_cells_checked", False),
                  patch.object(vm, "_steps_checked", True), patch.object(vm, "_trial_checked", True),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                group = [dict(op="write", path="prefix", data="x"), dict(op="shell", source=":")]
                for f in (lambda: vm.shell(":"), vm.cell_close, lambda: vm.trial(":", language="shell"),
                          lambda: vm.batch(group), lambda: vm.run_steps(group, atomic=False),
                          lambda: vm.batch([dict(op="run_steps", steps=group)])):
                    with self.assertRaises(NotImplementedError):
                        f()
                    wire.assert_called_once_with("info", {})
                    wire.reset_mock()
            self.assertTrue(vm.exec("test ! -e prefix")["ok"])

    def test_syntax_error_keeps_state(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                vm.checked("shell", source="key=valid")
                for forked in (False, True):
                    bad = vm.shell("if", forked=forked)
                    self.assertFalse(bad["ok"], bad)
                    self.assertTrue(bad["running"], bad)
                    self.assertIn("syntax", bad["stderr"].lower())
                    self.assertEqual(vm.shell("echo $key")["stdout"], "valid\n")

    def test_shell_inheritance_and_recovery(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as vm:
                self.assertTrue(vm.shell('v=one; show() { printf %s "$v"; }')["running"])
                with vm.popen("printf hello; touch ready; cat") as job:
                    vm.checked("exec", cmd="until test -e ready; do sleep .01; done")
                    child = vm.shell('show; v=two; show >child; printf 123456 >&2; exit 93',
                                     forked=True, limit=4, capture="head_tail")
                    self.assertEqual((child["ok"], child["running"], child["code"]), (False, True, 93), child)
                    self.assertEqual((child["stdout"], child["stderr"], vm.read("child")), ("one", "1256", "two"))
                    self.assertEqual(vm.shell("show")["stdout"], "one")
                    test = vm.trial("v=x; show; rm child; return 37", language="shell")
                    self.assertEqual((test["ok"], test["code"], test["stdout"]), (False, 37, "x"), test)
                    self.assertIn("rewind_us", test)
                    self.assertEqual(vm.read("child"), "two")
                    vm.mark()
                    r = vm.run_steps([dict(op="shell", source="v=y; show >child; show"),
                                      dict(op="cell_close"), dict(op="exec", cmd="exit 9")])
                    self.assertTrue(r["rolled_back"], r)
                    self.assertEqual(r["results"][0]["stdout"], "y")
                    self.assertEqual(vm.shell("show")["stdout"], "one")
                    self.assertEqual(vm.read("child"), "two")
                    vm.cell_close()
                    vm.rewind()
                    vm.unmark()
                    self.assertEqual(vm.shell("show")["stdout"], "one")
                    timeout = vm.shell("sleep 10 & wait", forked=True, timeout_ms=100)
                    self.assertEqual((timeout["timed_out"], timeout["running"], timeout["code"]),
                                     (True, False, 124), timeout)
                    self.assertEqual(job.communicate(b"\x00tail").stdout, b"hello\x00tail")
                self.assertEqual(vm.shell('printf %s "$v"')["stdout"], "")
                vm.cell_close()

    def test_derived_workers(self):
        with Box(checkpoints=True) as vm:
            vm.checked("shell", source="n=22")
            replies = vm.batch([dict(op="shell", source='n=44; echo "$n"'),
                                dict(op="shell", source="return 22")], atomic=True)
            self.assertEqual((replies[0]["stdout"], replies[1]["ok"]), ("44\n", False))
            seed = vm.template()
        with seed, seed.rollouts(2, language="shell") as workers:
            plans = [f"echo $((n+{i})); n=0" for i in range(24)]
            self.assertEqual([r["stdout"] for r in workers.map(plans)],
                             [f"{i+22}\n" for i in range(len(plans))])

    @unittest.skipUnless(has_image("python"), "requires Python image")
    def test_disposable_python(self):
        with Box("python", memory=256, checkpoints=True) as vm:
            vm.checked("python", source="from pathlib import Path\nv=[1]")
            sub = vm.python("v.append(2); print(v); Path('p').write_text('done')", forked=True)
            self.assertEqual((sub["stdout"], vm.read("p")), ("[1, 2]\n", "done"))
            r = vm.run_steps([dict(op="python", source="print(v); v.clear(); Path('p').unlink()"),
                              dict(op="python", source="print(v)")], dry_run=True)
            self.assertEqual([a["stdout"] for a in r["results"]], ["[1]\n", "[]\n"])
            self.assertEqual(vm.python("print(v, Path('p').read_text())")["stdout"], "[1] done\n")
            vm.cell_close()

    @unittest.skipUnless(has_image("node"), "requires Node image")
    def test_promises_and_trials(self):
        with Box("node", memory=256, checkpoints=True) as vm:
            vm.checked("javascript", source="let x={n:17}")
            src = "new Promise(ok => setTimeout(() => { console.log(++x.n); ok() }, 10))"
            self.assertEqual(vm.trial(src, language="javascript")["stdout"], "18\n")
            self.assertEqual(vm.javascript(src)["stdout"], "18\n")
            rejected = vm.javascript("Promise.reject(new Error('cell error'))")
            self.assertFalse(rejected["ok"])
            self.assertIn("cell error", rejected["stderr"])
            with vm.fork() as other:
                self.assertEqual(other.javascript(src)["stdout"], "19\n")
            self.assertEqual(vm.javascript("console.log(x.n)")["stdout"], "18\n")
            vm.cell_close()
