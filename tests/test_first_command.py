"""The first heavy command must find huge pages, and rebuilding them must not change the guest."""
import hashlib
import sys
import unittest

from bloodbox import Box, ROOT

FILL = ("dd if=/dev/zero bs=1M count=6 2>/dev/null | tr '\\0' x >/dev/shm/f; "
        "i=0; while [ $i -lt 40000 ]; do i=$((i+1)); done; sha256sum </dev/shm/f")
EXPECTED = hashlib.sha256(b"x" * (6 << 20)).hexdigest()


def rss(vm):
    with open(f"/proc/{vm.process.pid}/smaps_rollup") as file:
        return next(int(line.split()[1]) for line in file if line.startswith("Rss:"))


def huge(vm):
    with open(f"/proc/{vm.process.pid}/smaps_rollup") as file:
        return next(int(line.split()[1]) for line in file if line.startswith("AnonHugePages:"))


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class FirstCommand(unittest.TestCase):
    def check(self, vm):
        self.assertIn(EXPECTED, vm.exec(FILL)["stdout"])

    def test_long_command_repairs_pages(self):
        for boot in ("auto", "cold"):
            with self.subTest(boot), Box("alpine", memory=128, boot=boot, page_policy="huge") as vm:
                vm.exec("true")
                before = huge(vm)
                for _ in range(5):
                    vm.exec("true")
                self.assertLessEqual(huge(vm), before)  # quick commands allocate nothing
                self.check(vm)
                self.assertGreater(huge(vm), before)

    def test_short_commands_prepare_only_what_follows(self):
        with Box("alpine", page_policy="huge") as vm:
            if not vm.info()["prefetch"]:
                self.skipTest("KVM cannot prepare translations")
            vm.exec("printf keep >kept")
            before = rss(vm)
            for i in range(20):
                self.assertEqual(vm.exec(f"echo $(({i} + 1)) | cat")["stdout"], f"{i + 1}\n")
            # Only prepare small windows in the few blocks that grow.
            self.assertLess(rss(vm) - before, 4096)
            with vm.fork() as copy:
                self.assertEqual(copy.exec("cat kept")["stdout"], "keep")
                self.check(copy)
            vm.mark()
            self.check(vm)
            vm.rewind()
            self.assertEqual(vm.exec("cat kept; ls /dev/shm")["stdout"], "keep")

    def test_large_write_after_first_loop(self):
        from bench.workload import STEPS

        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image):
                with Box(image) as prepare:
                    prepare.checked("exec", cmd="true")
                with Box(image) as vm:
                    vm.checked("exec", cmd="printf ready")
                    for cmd, expected in STEPS:
                        self.assertEqual(vm.checked("exec", cmd=cmd)["stdout"], expected)
                    self.check(vm)
                    self.assertEqual(vm.checked("exec", cmd="sh /tmp/total.sh 7 3")["stdout"], "10\n")

    def test_prepared_boot_pages_are_private(self):
        # Leave a partial 2 MiB block at the end of RAM.
        path = ROOT / "state/.boot.ubuntu.73.1"
        path.unlink(missing_ok=True)
        self.addCleanup(path.unlink, missing_ok=True)
        with Box("ubuntu", memory=73) as prepare:
            prepare.checked("exec", cmd="true")

        def boot_state():
            with path.open("rb") as f:
                return path.stat().st_blocks, hashlib.file_digest(f, "sha256").digest()

        saved = boot_state()
        with Box("ubuntu", memory=73, page_policy="huge") as vm:
            self.check(vm)
            with Box("ubuntu", memory=73, page_policy="huge") as other:
                other.checked("exec", cmd="test ! -e /dev/shm/f")
                other.checked("exec", cmd="echo other >/dev/shm/f")
                self.assertIn(EXPECTED, vm.checked("exec", cmd="sha256sum /dev/shm/f")["stdout"])
        self.assertEqual(boot_state(), saved)

    def test_checkpoints_of_a_repaired_vm_are_exact(self):
        with Box("alpine", memory=128, page_policy="huge") as vm:
            vm.shell("KEY=kept")
            self.check(vm)
            with vm.savepoint():
                vm.write("later", "x")
                self.check(vm)
            self.assertNotEqual(vm.exec("test -e later")["code"], 0)
            with vm.fork() as copy:
                self.check(copy)
                self.assertEqual(copy.shell("printf %s $KEY")["stdout"], "kept")
            self.assertEqual(vm.shell("printf %s $KEY")["stdout"], "kept")
            self.check(vm)

    def test_no_repair_inside_a_rollback_point(self):
        with Box("alpine", memory=128, page_policy="huge") as vm:
            vm.exec("true")
            vm.mark()
            self.check(vm)
            vm.rewind()
            self.assertEqual(vm.exec("test ! -e /dev/shm/f")["code"], 0)
            self.check(vm)
            vm.rewind()
            vm.unmark()
            self.check(vm)

    def test_mitigations_are_an_explicit_choice(self):
        flag = "grep -c mitigations=off /proc/cmdline"
        with Box("alpine", mitigations="off") as off, Box("alpine") as on:
            self.assertEqual(off.exec(flag)["stdout"], "1\n")
            self.assertEqual(on.exec(flag)["stdout"], "0\n")
            with off.fork() as copy:
                self.assertEqual(copy.exec(flag)["stdout"], "1\n")
        for bad in (dict(mitigations="on"), dict(mitigations="off", kernel="ubuntu", memory=512),
                    dict(mitigations="off", snapshot="any")):
            with self.assertRaises(ValueError):
                Box("alpine", **bad)


if __name__ == "__main__":
    unittest.main()
