"""Copied and shared restores have the same contents, undo and lineage."""
import hashlib
import sys
import unittest
from uuid import uuid4

from bloodbox import Box, ToolError


@unittest.skipUnless(sys.platform == "linux", "Linux restore policy")
class RestorePolicy(unittest.TestCase):
    def test_large_first_write_after_copy_and_rewind(self):
        name = "restore-" + uuid4().hex
        size = 12 * 1024 * 1024
        digest = hashlib.sha256(b"x" * size).hexdigest()
        with Box("ubuntu", memory=128) as source:
            source.write("original", "saved")
            source.snapshot(name)
            try:
                with Box("ubuntu", memory=128, snapshot=name, restore="copy") as vm:
                    # The first command fills holes in the copied RAM. Check
                    # both the new data and the pages that were already there.
                    cmd = f"head -c {size} /dev/zero | tr '\\000' x >large && sha256sum large"
                    self.assertEqual(vm.checked("exec", cmd=cmd)["stdout"].split()[0], digest)
                    self.assertEqual(vm.read("original"), "saved")
                    vm.write("original", "changed")
                    vm.rewind()
                    self.assertEqual(vm.read("original"), "saved")
                    self.assertTrue(vm.exec("test ! -e large")["ok"])
            finally:
                source.delete(name)

    def test_policies_are_equivalent(self):
        for policy in ("copy", "shared", "auto"):
            for image, memory, cpus in (("alpine", 64, 1), ("ubuntu", 160, 1)):
                with self.subTest(policy=policy, image=image), \
                        Box(image, memory=memory, cpus=cpus, restore=policy) as vm:
                    vm.checked("exec", cmd="dd if=/dev/urandom of=blob bs=1M count=9")
                    digest = vm.checked("exec", cmd="sha256sum blob")["stdout"]
                    vm.write("x", "seed")
                    with vm.popen("cat") as pipe, vm.template() as seed, \
                            seed.branch() as child, seed.branch() as sibling:
                        self.assertEqual(child.info()["page_policy"] == "cow", policy == "shared" or
                                         (policy == "auto" and child.info()["page_policy"] == "cow"))
                        self.assertEqual(child.attach_process(pipe.id).communicate(b"child").stdout, b"child")
                        for turn in range(3):
                            self.assertEqual(child.checked("exec", cmd="sha256sum blob")["stdout"], digest)
                            child.checked("exec", cmd="rm blob; dd if=/dev/urandom of=other bs=1M count=14")
                            child.write("x", f"turn {turn}")
                            child.rewind()
                            self.assertEqual(child.read("x"), "seed")
                            self.assertFalse(child.exec("test -e other")["ok"])
                        # A mark after the first rewind, and one without any.
                        for branch in (child, sibling):
                            branch.write("x", "marked")
                            branch.mark()
                            branch.checked("exec", cmd="rm blob x")
                            branch.rewind()
                            self.assertEqual(branch.read("x"), "marked")
                            branch.unmark()
                            self.assertEqual(branch.checked("exec", cmd="sha256sum blob")["stdout"], digest)
                            with branch.fork() as grandchild:
                                branch.write("x", "later")
                                self.assertEqual(grandchild.read("x"), "marked")
                                grandchild.write("x", "own")
                                grandchild.rewind()
                                self.assertEqual(grandchild.read("x"), "marked")
                            branch.rewind()
                            self.assertEqual(branch.read("x"), "seed")
                    self.assertEqual(vm.read("x"), "seed")

    def test_named_checkpoint_after_rewind(self):
        for policy in ("copy", "shared"):
            names = ["restore-" + uuid4().hex for _ in range(2)]
            with self.subTest(policy=policy), Box(restore=policy) as vm:
                vm.write("x", "one")
                vm.snapshot(names[0])
                try:
                    vm.restore(names[0])
                    vm.write("x", "two")
                    vm.rewind()
                    vm.write("y", "three")
                    vm.snapshot(names[1])
                    vm.restore(names[1])
                    self.assertEqual((vm.read("x"), vm.read("y")), ("one", "three"))
                finally:
                    for name in names:
                        try:
                            vm.delete(name)
                        except ToolError:
                            pass

    def test_training_keeps_sharing(self):
        with Box() as vm:
            if not vm.info()["prefetch"]:
                self.skipTest("requires KVM_PRE_FAULT_MEMORY")
            vm.checked("exec", cmd="true")
            with vm.template(warmup="true") as seed, seed.branch() as child:
                self.assertGreater(child.info()["hint_pages"], 0)
                self.assertEqual(child.info()["page_policy"], "cow")
            # Training must leave the controller's own descriptors intact.
            self.assertTrue(vm.exec("true")["ok"])

    def test_validation(self):
        with self.assertRaises(ValueError):
            Box(restore="fast")


if __name__ == "__main__":
    unittest.main()
