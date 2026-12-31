"""A fork takes the pages that its source never changed from the saved boot state."""
import glob
import os
import subprocess
import sys
import unittest

from bloodbox import Box, ROOT

RAM_OFFSET = 262144
FILL = "mkdir -p /tmp/keep; head -c %d /dev/urandom >/tmp/keep/a; seq 40000 >/tmp/keep/b; "
DIGEST = "cat /tmp/keep/* | sha256sum"
SMP = (ROOT/"build/vmlinux-smp").exists()


def output(vm, command):
    return vm.checked("exec", cmd=command, timeout_ms=60000)["stdout"]


def template_mib(vm):
    """The size of the template that a fork keeps for its rewinds."""
    folder = f"/proc/{vm.process.pid}/fd/"
    found = [os.stat(folder + fd).st_blocks / 2048 for fd in os.listdir(folder)
             if "bloodbox-template" in os.readlink(folder + fd)]
    assert len(found) == 1, found
    return found[0]


def ram(vm):
    with vm.template() as seed:
        size = os.fstat(seed._file.fileno()).st_size - RAM_OFFSET
        return os.pread(seed._file.fileno(), size, RAM_OFFSET)


def controllers():
    found = subprocess.run(["pgrep", "-P", str(os.getpid()), "bloodbox"], capture_output=True, text=True)
    return set(found.stdout.split())


@unittest.skipUnless(sys.platform == "linux", "native macOS forks share their pages")
class Layers(unittest.TestCase):
    def same_ram(self, vm, child):
        # Neither guest runs between the fork and these templates.
        ours, theirs = ram(vm), ram(child)
        self.assertEqual(len(ours), len(theirs))
        different = [i for i in range(0, len(ours), 64) if ours[i:i+64] != theirs[i:i+64]]
        # KVM writes the time into one record of the guest when it loads a VM.
        self.assertLessEqual(len(different), 1)

    def test_the_fork_has_the_memory_of_its_source(self):
        for policy in ("auto", "small"):
            with self.subTest(policy=policy), Box("alpine", page_policy=policy) as vm:
                with vm.fork() as child:
                    self.same_ram(vm, child)
                # Replace cached files and leave freed and zeroed pages behind.
                output(vm, "head -c 25000000 /dev/zero | tr '\\000' x >/tmp/x; rm /tmp/x; "
                           "head -c 9000000 /dev/zero >/tmp/zeroes; " + FILL % 3000000)
                with vm.fork() as child:
                    self.same_ram(vm, child)
                    output(child, FILL % 2000000)
                    with child.fork() as leaf:
                        self.same_ram(child, leaf)

    def test_the_template_holds_only_changes(self):
        with Box("alpine") as vm:
            output(vm, FILL % 100000)
            with vm.fork() as child, child.fork() as leaf:
                self.assertLess(template_mib(child), 6)
                self.assertLess(template_mib(leaf), 6)
            with vm.template() as seed:
                self.assertGreater(os.fstat(seed._file.fileno()).st_blocks / 2048, 10)

    def test_rewinds_and_savepoints(self):
        for cpus in (1, 2)[:1 + SMP]:
            with self.subTest(cpus=cpus), Box("alpine", memory=128, cpus=cpus) as vm:
                digest = output(vm, FILL % 1500000 + DIGEST)
                vm.shell("STATE=kept")
                with vm.fork() as child:
                    self.assertLess(template_mib(child), 12)
                    for size in (1000, 40000000):
                        output(child, f"rm /tmp/keep/a; head -c {size} /dev/zero | tr '\\000' y >/tmp/new")
                        child.shell("STATE=lost")
                        child.rewind()
                        self.assertEqual(child.shell("echo $STATE")["stdout"], "kept\n")
                        self.assertEqual(output(child, "test ! -e /tmp/new; " + DIGEST), digest)
                    ticket = child.create_savepoint()
                    output(child, "rm /tmp/keep/b")
                    with child.fork() as leaf:
                        self.assertNotEqual(output(leaf, DIGEST), digest)
                    child.rollback(ticket)
                    self.assertEqual(output(child, DIGEST), digest)

    def test_a_large_change_needs_a_complete_template(self):
        with Box("alpine", memory=256) as vm:
            digest = output(vm, FILL % 110000000 + DIGEST)
            with vm.fork() as child:
                self.assertGreater(template_mib(child), 100)
                self.assertEqual(output(child, DIGEST), digest)

    def test_a_replaced_boot_state(self):
        # No other test uses this memory size, so none of them loses its file.
        with Box("alpine", memory=87) as vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            for name in glob.glob(str(ROOT/"state/.boot.alpine.87.1")):
                os.unlink(name)
            for _ in range(2):
                with vm.fork() as child:
                    self.assertGreater(template_mib(child), 10)
                    self.assertEqual(output(child, DIGEST), digest)
                Box("alpine", memory=87).close()  # publishes another boot state

    def test_a_fork_with_the_wrong_boot_state_starts_again(self):
        with Box("alpine", memory=87, boot="lean") as vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            with vm.fork() as child:
                self.assertEqual(output(child, DIGEST), digest)
            vm._saved_boot = True  # as if the file changed during the fork
            with vm.fork() as child:
                self.assertEqual(output(child, DIGEST), digest)
                self.assertGreater(template_mib(child), 10)

    def test_a_failed_fork_leaves_no_process(self):
        before = controllers()
        vm = Box("alpine")
        output(vm, "true")
        vm.process.kill()
        vm.process.wait()
        with self.assertRaises((OSError, RuntimeError)):
            vm.fork()
        vm.close()
        self.assertEqual(controllers() - before, set())


if __name__ == "__main__":
    unittest.main()
