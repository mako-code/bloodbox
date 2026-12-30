"""Job slots and guest time across native backends."""
import base64
import sys
import unittest
from unittest.mock import patch

from bloodbox import Box, ToolError


class PortableJobs(unittest.TestCase):
    def test_require_job_support(self):
        with Box() as vm, patch.object(vm, "_jobs_checked", False), \
                patch.object(vm, "_exchange", return_value={"ok":True}) as wire:
            with self.assertRaises(NotImplementedError):
                vm.parallel(["echo forbidden >flag"])
            wire.assert_called_once_with("info", {})

    def set_up_vm(self):
        vm = self.enterContext(Box(checkpoints=True))
        if sys.platform == "darwin" and vm.info().get("background_jobs") is not True:
            self.skipTest("update the guest for background jobs")
        return vm

    def test_bounded_jobs(self):
        vm = self.set_up_vm()
        with vm.start_job("printf 'first\\000'; printf second >&2; exit 23") as p:
            result = p.wait(base64=True)
            self.assertEqual(result["code"],23)
            self.assertFalse(result["running"])
            self.assertEqual(base64.b64decode(result["stdout"]),b"first\0")
            self.assertEqual(base64.b64decode(result["stderr"]),b"second")
            tail = p.poll(limit=2, base64=True)
            self.assertEqual((tail["stdout_bytes"],tail["stdout_total_bytes"]),(2,6))
            self.assertEqual(base64.b64decode(tail["stdout"]),b"t\0")
            self.assertTrue(tail["stdout_truncated"])
            self.assertEqual([j["slot"] for j in vm.jobs()],[1])
        self.assertEqual(vm.jobs(),[])

    def test_parallel_ownership(self):
        vm = self.set_up_vm()
        with vm.start_job("sleep 30",slot=2) as p:
            with self.assertRaises(ToolError):
                vm.parallel(["sleep 30","false"], concurrency=2)
            self.assertEqual([j["slot"] for j in vm.jobs()],[2])
            self.assertTrue(p.poll()["running"])
            results = vm.parallel(["printf A",["printf","B"],{"cmd":"cat","stdin":b"C"},
                                    "exit 4"],concurrency=2,first_slot=3)
            self.assertEqual([r["stdout"] for r in results],["A","B","C",""])
            self.assertEqual([r["code"] for r in results],[0,0,0,4])
        self.assertEqual(vm.jobs(),[])

    def test_freeze_and_branch(self):
        vm = self.set_up_vm()
        with vm.start_job("while [ ! -e go ]; do sleep .01; done; cat go",slot=5) as p:
            p.pause()
            vm.advance(10)
            self.assertTrue(p.poll()["running"])
            self.assertTrue(vm.jobs()[0]["paused"])
            with vm.savepoint():
                vm.write("go","try")
                p.resume()
                self.assertEqual(p.wait()["stdout"],"try")
            self.assertTrue(vm.jobs()[0]["paused"])
            with vm.fork() as child:
                child.write("go","branch")
                other = child.job(5)
                other.resume()
                self.assertEqual(other.wait()["stdout"],"branch")
            vm.write("go","parent")
            p.resume()
            self.assertEqual(p.wait()["stdout"],"parent")
