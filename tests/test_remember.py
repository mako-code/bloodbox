import json
import os
import unittest

from bloodbox import Box, ROOT, ToolError

SLOW = "sleep 1.1; head -c 16 /dev/urandom | sha256sum | tee result"


@unittest.skipUnless(os.uname().sysname == "Linux", "Linux only")
class Remember(unittest.TestCase):
    MEMORY = 72  # a history of its own

    def setUp(self):
        self.clean()
        self.addCleanup(self.clean)

    @staticmethod
    def files():
        return sorted((ROOT / "state").glob(".step.*"))

    def clean(self):
        for path in self.files():
            path.unlink()

    def box(self, **options):
        vm = Box("alpine", memory=self.MEMORY, **{"remember": True, **options})
        self.addCleanup(vm.close)
        return vm

    def run_slow(self, vm, command=SLOW, **options):
        reply = vm.exec(command, remember=True, **options)
        self.assertTrue(reply["ok"], reply)
        return reply["remembered"], reply["stdout"]

    def test_the_same_history_returns_the_same_state(self):
        def start():
            vm = self.box()
            vm.write("input", "a")
            vm.exec("mkdir -p out; cp input out/")
            vm.read("input")  # does not count
            return vm
        first, second = start(), start()
        known, output = self.run_slow(first)
        self.assertFalse(known)
        second.info()
        self.assertEqual(self.run_slow(second), (True, output))
        self.assertEqual(second.read("result"), output)
        self.assertEqual(second.read("out/input"), "a")
        # The history continues, and both VMs are independent.
        self.assertEqual(self.run_slow(first, "sleep 1.1; cat result; echo more >>result"), (False, output))
        self.assertEqual(self.run_slow(second, "sleep 1.1; cat result; echo more >>result"), (True, output))
        first.write("result", "changed")
        self.assertEqual(second.read("result"), output + "more\n")
        self.assertNotEqual(first.exec("cat /proc/sys/kernel/random/uuid")["stdout"],
                            second.exec("cat /proc/sys/kernel/random/uuid")["stdout"])

    def test_every_transport_has_the_same_history(self):
        output = self.run_slow(self.prepared(transport="shared"))[1]
        self.assertEqual(self.run_slow(self.prepared(transport="pipe")), (True, output))

    def prepared(self, **options):
        vm = self.box(**options)
        vm.write("input", "a")
        vm.exec("true")
        return vm

    def test_a_different_history_runs_again(self):
        vm = self.prepared()
        self.assertFalse(self.run_slow(vm)[0])
        for change in (lambda v: v.write("input", "b"), lambda v: v.write("input", b"\0"),
                       lambda v: v.exec("true", env={"A": "1"}), lambda v: v.shell("A=1"),
                       lambda v: v.exec_many(["true"])):
            other = self.prepared()
            change(other)
            self.assertFalse(self.run_slow(other)[0])
            other.close()
        self.assertFalse(self.run_slow(self.prepared(), env={"A": "1"})[0])
        self.assertTrue(self.run_slow(self.prepared())[0])

    @unittest.skipUnless((ROOT / "build/vmlinux-link").exists(), "make link")
    def test_a_network_is_a_different_history(self):
        self.assertFalse(self.run_slow(self.prepared())[0])
        self.assertFalse(self.run_slow(self.prepared(allow_hosts=["example.com"]))[0])

    def test_unknown_states_are_not_kept(self):
        vm = self.box()
        vm.start_job("sleep 100")
        self.run_slow(vm)
        marked = self.box()
        marked.mark()
        self.run_slow(marked)
        marked.write("x", "")
        marked.rewind()
        marked.unmark()
        self.run_slow(marked)
        late = self.box()
        self.assertTrue(late.exec("sleep 5", timeout_ms=300)["timed_out"])
        self.run_slow(late)
        self.assertEqual(self.files(), [])

    def test_only_slow_successes_are_kept(self):
        vm = self.box()
        self.assertFalse(vm.exec("true", remember=True)["remembered"])
        self.assertFalse(vm.exec("sleep 1.1; false", remember=True)["ok"])
        self.assertEqual(self.files(), [])

    def test_it_has_to_be_enabled(self):
        with Box("alpine") as vm:
            with self.assertRaisesRegex(ToolError, "remember"):
                vm.checked("exec", cmd="true", remember=True)
        with self.assertRaises(ToolError):
            self.box().checked("write", path="x", data="", remember=True)
        for options in ({"remember": -1}, {"remember": "yes"}, {"snapshot": "x", "remember": True}):
            with self.assertRaises(ValueError):
                Box("alpine", **options)

    def test_damaged_and_old_results_run_again(self):
        self.assertFalse(self.run_slow(self.box())[0])
        record, snapshot = sorted(self.files(), key=lambda p: len(p.name))
        content = record.read_text()
        record.write_text(content[:50])
        self.assertFalse(self.run_slow(self.box())[0])  # also removes the record
        self.clean()
        self.assertFalse(self.run_slow(self.box())[0])
        next(p for p in self.files() if p.name.endswith(".bb")).unlink()
        self.assertFalse(self.run_slow(self.box())[0])
        self.assertTrue(self.run_slow(self.box())[0])
        os.truncate(next(p for p in self.files() if p.name.endswith(".bb")), 100)
        self.assertFalse(self.run_slow(self.box())[0])
        self.assertTrue(self.run_slow(self.box())[0])
        record = min(self.files(), key=lambda p: len(p.name))
        entry = json.loads(record.read_text())
        record.write_text(json.dumps(dict(entry, boot="another")))
        self.assertFalse(self.run_slow(self.box())[0])

    def test_the_least_recently_used_results_are_removed_first(self):
        for name in "abc":
            self.run_slow(self.box(), f"sleep 1.1; head -c 8000000 /dev/urandom >{name}")
        records = {p: json.loads(p.read_text())["bytes"] for p in self.files() if len(p.name) == 70}
        self.assertEqual(len(records), 3)
        # Sparse checkpoints can differ enough that 2.5 times the largest
        # fits all three. Set the limit just below their combined size.
        limit = (sum(records.values()) - 1) // (1 << 20)
        self.assertGreaterEqual(min(records.values()), 1 << 20)  # any two still fit
        self.assertTrue(self.run_slow(self.box(), "sleep 1.1; head -c 8000000 /dev/urandom >a")[0])
        self.box(remember=limit).info()
        self.assertEqual(len(self.files()), 4)
        self.assertTrue(self.run_slow(self.box(), "sleep 1.1; head -c 8000000 /dev/urandom >a")[0])
        self.assertFalse(self.run_slow(self.box(), "sleep 1.1; head -c 8000000 /dev/urandom >b")[0])


if __name__ == "__main__":
    unittest.main()
