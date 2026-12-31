"""New guest memory is prepared in bulk while a command fills it, without changing the guest."""
import hashlib
import sys
import unittest

from bloodbox import Box, ROOT

MIB = 1 << 20
FILL = "yes bloodbox | head -c {0} >/tmp/f; sha256sum </tmp/f"


def expected(size):
    line = b"bloodbox\n"
    return hashlib.sha256((line * (size // len(line) + 1))[:size]).hexdigest()


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class NewMemory(unittest.TestCase):
    def fill(self, vm, size):
        """Fill memory and return how many KiB the VMM prepared meanwhile."""
        before = vm.info()["readahead_kib"]
        self.assertIn(expected(size), vm.checked("exec", cmd=FILL.format(size), timeout_ms=60000)["stdout"])
        return vm.info()["readahead_kib"] - before

    def supported(self, vm):
        info = vm.info()
        if not info["prefetch"]:
            self.assertFalse(info["ram_readahead"])
            self.skipTest("KVM cannot prepare translations")
        self.assertTrue(info["ram_readahead"])

    def test_long_fill(self):
        for cpus in (1, 4) if (ROOT/"build/vmlinux-smp").exists() else (1,):
            with self.subTest(cpus=cpus), Box("alpine", memory=256, cpus=cpus, page_policy="small") as vm:
                self.supported(vm)
                vm.exec("true")
                self.assertGreater(self.fill(vm, 48 * MIB), 16 * 1024)

    def test_short_commands_prepare_nothing(self):
        with Box("alpine", memory=256, page_policy="small") as vm:
            self.supported(vm)
            for _ in range(5):
                vm.exec("true")
            self.assertEqual(vm.info()["readahead_kib"], 0)

    def test_little_is_prepared_for_nothing(self):
        # One page in each of 1,024 places is too little to look ahead.
        script = "i=0; while [ $i -lt 1024 ]; do dd if=/dev/zero of=/tmp/s bs=4k count=1 seek=$((i*16)) " \
                 "conv=notrunc 2>/dev/null; i=$((i+1)); done"
        with Box("alpine", memory=256, page_policy="small") as vm:
            self.supported(vm)
            vm.exec("true")
            vm.checked("exec", cmd=script, timeout_ms=60000)
            self.assertLessEqual(vm.info()["readahead_kib"], 64 * 1024)

    def test_copies_and_checkpoints_are_exact(self):
        with Box("alpine", memory=256, page_policy="small") as vm:
            self.supported(vm)
            self.fill(vm, 24 * MIB)
            digest = expected(24 * MIB)
            with vm.template() as template, template.branch() as branch, vm.fork() as fork:
                for copy in (branch, fork):
                    self.assertIn(digest, copy.exec("sha256sum </tmp/f")["stdout"])
                    self.assertGreater(self.fill(copy, 64 * MIB), 16 * 1024)
                    copy.rewind()
                    self.assertIn(digest, copy.exec("sha256sum </tmp/f")["stdout"])
            with vm.savepoint():
                self.assertEqual(self.fill(vm, 32 * MIB), 0)
            self.assertIn(digest, vm.exec("sha256sum </tmp/f")["stdout"])

    def test_can_be_turned_off(self):
        for options in (dict(ram_readahead=False), dict(prefetch=False)):
            with self.subTest(options), Box("alpine", memory=256, page_policy="small", **options) as vm:
                self.assertFalse(vm.info()["ram_readahead"])
                self.assertEqual(self.fill(vm, 16 * MIB), 0)
                self.assertEqual(vm.info()["readahead_scans"], 0)


if __name__ == "__main__":
    unittest.main()
