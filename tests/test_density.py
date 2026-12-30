"""Fresh compact kernel code sharing never changes VM state."""
import unittest
import uuid

from bloodbox import Box, ToolError, ROOT


@unittest.skipUnless((ROOT/"build/kernel-text").exists(), "make density")
class KernelSharing(unittest.TestCase):
    def test_share_only_code_and_keep_independent_state(self):
        for image in ("alpine","ubuntu"):
            with self.subTest(image=image), Box(image) as left, Box(image) as right:
                ids = []
                for vm, value in [(left,"one"),(right,"two")]:
                    vm.checked("shell",source=f'n={value}; echo "$n" >value')
                    ids.append(vm.exec("cat /proc/sys/kernel/random/boot_id")["stdout"])
                    self.assertEqual(vm.info()["shared_kernel_kib"],0)
                    r = vm.trim(share_kernel=True)
                    self.assertGreater(r["shared_kernel_kib"],0)
                    self.assertEqual(vm.info()["shared_kernel_kib"],r["shared_kernel_kib"])
                    self.assertEqual(vm.trim(share_kernel=True)["shared_kernel_kib"],r["shared_kernel_kib"])
                    attempt = vm.trial("n=changed; rm value; printf changed", language="shell")
                    self.assertEqual(attempt["stdout"], "changed")
                    self.assertEqual(vm.shell("printf %s \"$n\"")["stdout"],value)
                    self.assertEqual(vm.read("value"),value+"\n")
                    vm.mark()
                    with self.assertRaises(ToolError):
                        vm.trim(share_kernel=True)
                    vm.shell("n=changed; rm value")
                    vm.rewind()
                    vm.unmark()
                    self.assertEqual(vm.shell("printf '%s-' \"$n\"; cat value")["stdout"],value+"-"+value+"\n")
                self.assertNotEqual(ids[0],ids[1])
                self.assertEqual(left.read("value"), "one\n")
                self.assertEqual(right.read("value"),"two\n")

    def test_independent_checkpoint(self):
        for mem in (64,128):
            name = "dense-"+uuid.uuid4().hex
            with self.subTest(memory=mem), Box(memory=mem) as vm:
                vm.write("state","saved")
                vm.trim(share_kernel=True)
                vm.snapshot(name)
                try:
                    with vm.fork() as child:
                        self.assertEqual(child.read("state"),"saved")
                        self.assertEqual(child.info()["shared_kernel_kib"],0)
                        child.write("state","new")
                        child.rewind()
                        self.assertEqual(child.read("state"), "saved")
                    vm.restore(name)
                    self.assertEqual(vm.info()["shared_kernel_kib"],0)
                    self.assertTrue(vm.exec("test $(cat state) = saved")["ok"])
                    with self.assertRaises(ToolError):
                        vm.trim(share_kernel=True)
                    self.assertEqual(vm.read("state"),"saved")
                finally:
                    vm.delete(name)
