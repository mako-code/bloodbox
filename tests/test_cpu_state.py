"""A register gate on every guest CPU during capture and resume."""
import unittest
from bloodbox import ROOT
from bench import cpu_state


@unittest.skipUnless((ROOT/"build/guest-state").exists() and (ROOT/"build/vmlinux-smp").exists(),
                     "make build/guest-state smp")
class LiveCPU(unittest.TestCase):
    def test_correct_after_rewind_fork_and_durable_restore(self):
        for kernel in [None] + (["ubuntu"] if (ROOT / "build/kernels/ubuntu/initrd").is_file() else []):
            with self.subTest(kernel=kernel):
                rows = cpu_state.verify(kernel,cpus=4,per_core=2,rounds=2,checks=2)
                self.assertEqual(sum(r["worker_checks"] for r in rows), 88)
                self.assertIn(rows[0]["vector_bits"], (128,256,512))
