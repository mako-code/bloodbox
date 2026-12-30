"""One checked, transactional multi-file agent call."""
import json
import subprocess
import unittest

from bloodbox import Box, ROOT

CHANGES = [{"path": "add.sh", "old": "$1 - $2", "data": "$1 + $2"},
           {"path": "expect", "old": "zero", "data": "10"}]
TEST = 'test "$(sh add.sh 7 3)" = "$(cat expect)" && echo pass'


class Patch(unittest.TestCase):
    def prepare(self, vm):
        vm.write("add.sh", "echo $(( $1 - $2 ))")
        vm.write("expect", "zero")
        vm.checked("exec", cmd="chmod 755 add.sh")

    def exercise(self, vm):
        before = vm.read_many(["add.sh", "expect"])
        bad = vm.patch([CHANGES[0], {"path":"missing", "old":"x", "data":"y"}])
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["patch"]["failed_index"], 1)
        self.assertFalse(bad["patch"]["checked"])
        self.assertEqual(vm.read_many(before), before)
        vm.mark()
        vm.write("prior", "kept")
        failed = vm.patch(CHANGES, check="rm prior; echo evidence >side; printf tail; exit 7")
        self.assertEqual(failed["code"], 7)
        self.assertFalse(failed["patch"]["committed"])
        self.assertEqual(failed["stdout"], "tail")
        self.assertEqual(vm.read("prior"), "kept")
        self.assertFalse(vm.call("read", path="side")["ok"])
        self.assertEqual(vm.read_many(before), before)
        timeout = vm.patch(CHANGES, check="touch zz; sleep 60", timeout_ms=100)
        self.assertTrue(timeout["timed_out"])
        self.assertFalse(vm.call("read", path="zz")["ok"])
        self.assertEqual(vm.read_many(before), before)
        test = vm.patch(CHANGES, check=TEST, dry_run=True)
        self.assertEqual(test["stdout"], "pass\n")
        self.assertTrue(test["ok"])
        self.assertFalse(test["patch"]["committed"])
        self.assertEqual(vm.read_many(before), before)
        ok = vm.patch(CHANGES, check=TEST)
        self.assertTrue(ok["patch"]["committed"])
        self.assertEqual(ok["patch"]["completed"], 2)
        vm.checked("exec", cmd="test -x add.sh")
        self.assertEqual(vm.read("expect"), "10")
        vm.rewind()
        vm.unmark()
        self.assertEqual(vm.read_many(before), before)
        self.assertFalse(vm.call("read", path="prior")["ok"])

    def test_patch(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as vm:
                self.prepare(vm)
                self.exercise(vm)
                with vm.fork() as child:
                    self.exercise(child)
                with vm.attempt():
                    result = vm.patch(CHANGES, check=TEST)
                    self.assertTrue(result["patch"]["committed"])
                self.assertEqual(vm.read("expect"), "zero")

    def test_invalid_changes(self):
        with Box() as vm:
            self.prepare(vm)
            with self.assertRaises(ValueError):
                vm.patch([{"path":"expect","old":"zero"}])
            for bad in ([], CHANGES*33, [dict(path="no", old="", data="disk")],
                        [dict(path="../invalid", old="x", data="a")]):
                self.assertFalse(vm.call("patch", edits=bad)["ok"])
            self.assertEqual(vm.read("expect"), "zero")

    def test_mcp(self):
        def call(name, **args):
            return {"method":"tools/call", "params":{"name":name, "arguments":args}}
        reqs = [{"method":"initialize", "params":{}},
                call("write", path="expect", data="zero"),
                call("patch", edits=[dict(**CHANGES[1], op="stop")]),
                call("patch", edits=[CHANGES[1]], check="printf log-error; exit 1",
                     limit=5, capture="tail"),
                call("read", path="expect"),
                call("patch", edits=[CHANGES[1]], check="test $(cat expect) = 10"),
                call("read", path="expect")]
        replies = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=30, check=True,
            input="".join(json.dumps(dict(jsonrpc="2.0", id=i, **r))+"\n" for i,r in enumerate(reqs)),
            capture_output=True, text=True)
        rows = [json.loads(r) for r in replies.stdout.splitlines()]
        self.assertEqual(rows[2]["error"]["code"], -32602)
        def output(i):
            return json.loads(rows[i]["result"]["content"][0]["text"])
        self.assertEqual(output(3)["stdout"], "error")
        self.assertFalse(output(3)["patch"]["committed"])
        self.assertEqual(output(4)["stdout"], "zero")
        self.assertTrue(output(5)["patch"]["committed"])
        self.assertEqual(output(6)["stdout"], "10")
