"""A durable snapshot shares unchanged pages with the saved boot state, but does not depend on it."""
import os
import shutil
import sys
import tempfile
import unittest
import uuid

from bloodbox import Box, ROOT
from tests.test_layers import DIGEST, FILL, RAM_OFFSET, output, ram, template_mib


@unittest.skipUnless(sys.platform == "linux", "native macOS snapshots have their own format")
class SharedSnapshots(unittest.TestCase):
    def save(self, vm, method="boot", **options):
        name = "shared-" + uuid.uuid4().hex
        reply = vm.snapshot(name, **options)
        self.addCleanup(self.path(vm, name).unlink, missing_ok=True)
        if not reply["reflink"]:
            self.skipTest("this file system cannot share blocks")
        self.assertEqual(reply["snapshot_method"], method)
        return name, reply

    @staticmethod
    def path(vm, name):
        cpus = f"-c{vm.cpus}" if vm.cpus > 1 else ""
        return ROOT/f"state/{vm.image}.{vm.memory}{cpus}.{name}.bb"

    def boot(self, memory, **options):
        """A VM that started from a saved boot state which no other test uses."""
        Box("alpine", memory=memory, **options).close()
        return Box("alpine", memory=memory, **options), ROOT/f"state/.boot.alpine.{memory}.1"

    def check(self, vm, name, digest):
        with Box("alpine", memory=vm.memory, snapshot=name) as copy:
            self.assertEqual(output(copy, DIGEST), digest)

    def test_the_copy_has_the_memory_of_its_source(self):
        for policy in ("auto", "small"):
            vm, _ = self.boot(84, page_policy=policy)
            with self.subTest(policy=policy), vm:
                # Replace cached files and leave freed and zeroed pages behind.
                output(vm, "head -c 25000000 /dev/zero | tr '\\000' x >/tmp/x; rm /tmp/x; "
                           "head -c 9000000 /dev/zero >/tmp/zeroes; " + FILL % 3000000)
                name, _ = self.save(vm)
                source = ram(vm)
                with Box("alpine", memory=84, snapshot=name, page_policy=policy) as copy:
                    ours = ram(copy)
                different = [i for i in range(0, len(ours), 64) if ours[i:i+64] != source[i:i+64]]
                # KVM writes the time into one record of the guest when it loads a VM.
                self.assertLessEqual(len(different), 1)

    def test_it_writes_little_and_so_does_the_next_save(self):
        vm, _ = self.boot(84)
        with vm:
            output(vm, "echo x >/tmp/x")
            _, first = self.save(vm)
            self.assertLess(first["ram_written_bytes"], 8 << 20)
            _, second = self.save(vm)
            self.assertLess(second["ram_written_bytes"], (1 << 20) + first["ram_written_bytes"])

    def test_it_needs_nothing_of_the_boot_state(self):
        vm, boot = self.boot(83)
        with vm, tempfile.TemporaryDirectory(dir=ROOT/"state") as folder:
            digest = output(vm, FILL % 100000 + DIGEST)
            name, _ = self.save(vm)
            self.check(vm, name, digest)
            shutil.copyfile(boot, folder + "/other")
            with open(folder + "/other", "r+b") as other:
                other.seek(RAM_OFFSET)
                other.write(b"\xff" * (30 << 20))
            os.replace(folder + "/other", boot)
            self.check(vm, name, digest)
            os.truncate(boot, 1 << 20)
            self.check(vm, name, digest)
            boot.unlink()
            self.check(vm, name, digest)

    def test_a_boot_state_edited_in_place(self):
        vm, boot = self.boot(82)
        with vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            name, _ = self.save(vm)
            with open(boot, "r+b") as file:
                file.seek(RAM_OFFSET)
                file.write(b"\xff" * (30 << 20))
            try:
                self.check(vm, name, digest)
                # The running VM must not share the damaged pages either.
                again = "shared-" + uuid.uuid4().hex
                reply = vm.snapshot(again)
                self.addCleanup(self.path(vm, again).unlink, missing_ok=True)
                self.assertNotEqual(reply["snapshot_method"], "boot")
                self.check(vm, again, digest)
            finally:
                boot.unlink()

    def test_a_record_with_another_name(self):
        vm, _ = self.boot(84)
        with vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            name, _ = self.save(vm)
            data = self.path(vm, name).read_bytes()[:RAM_OFFSET]
            at = data.index(b"state/.boot.")
            for wrong in (b"state/.boot./../x\0", b"/etc/passwd\0", b"x" * 256):
                with open(self.path(vm, name), "r+b") as file:
                    file.seek(at)
                    file.write(wrong)
                self.check(vm, name, digest)

    def test_forks_share_as_well(self):
        vm, _ = self.boot(84)
        with vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            with vm.fork() as child:
                name, _ = self.save(child)
            self.check(vm, name, digest)

    def test_a_restored_vm_saves_and_forks_from_the_boot_state(self):
        vm, boot = self.boot(81)
        with vm:
            output(vm, FILL % 1500000)
            name, _ = self.save(vm)
        with Box("alpine", memory=81, snapshot=name) as copy:
            digest = output(copy, "echo more >/tmp/keep/c; " + DIGEST)
            again, _ = self.save(copy)
            with copy.fork() as child:
                self.assertLess(template_mib(child), 12)
                self.assertEqual(output(child, DIGEST), digest)
                output(child, "rm -r /tmp/keep")
                child.rewind()
                self.assertEqual(output(child, DIGEST), digest)
            boot.unlink()
            with copy.fork() as child:
                self.assertEqual(output(child, DIGEST), digest)
            self.check(copy, again, digest)

    def test_a_vm_that_changed_a_lot_continues_from_its_last_save(self):
        vm, _ = self.boot(84)
        with vm:
            digest = output(vm, FILL % 25000000 + DIGEST)
            self.save(vm)
            name, reply = self.save(vm, "previous")
            self.assertLess(reply["ram_written_bytes"], 4 << 20)
            self.check(vm, name, digest)

    def test_a_save_without_waiting_writes_its_own_pages(self):
        vm, _ = self.boot(84)
        with vm:
            digest = output(vm, FILL % 100000 + DIGEST)
            name = "shared-" + uuid.uuid4().hex
            self.assertNotEqual(vm.snapshot(name, durable=False)["snapshot_method"], "boot")
            self.addCleanup(self.path(vm, name).unlink, missing_ok=True)
            self.check(vm, name, digest)


if __name__ == "__main__":
    unittest.main()
