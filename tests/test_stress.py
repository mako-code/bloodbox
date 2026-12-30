"""Small checks of the stress harness in KVM. Run make stress for the full suite."""
import unittest

from bloodbox import Box, ROOT
from bench import stress


@unittest.skipUnless((ROOT/"build/stress.sqfs").exists() and (ROOT/"build/vmlinux-smp").exists(),
                     "run make stress-image for the Ubuntu stress guest")
class GuestWorkloads(unittest.TestCase):
    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "requires make storage")
    def test_persistent_io(self):
        result = stress.storage(4, mib=32, transactions=25)
        self.assertEqual(result["sqlite"]["commits"], 200)
        self.assertEqual(result["restores"], 2)

    def test_smp_stress(self):
        with Box("stress", cpus=4, memory=1024) as guest:
            result = stress.stress_ng(guest, "cpu_vm", 2)
            self.assertEqual(result["passed"], 6)
            self.assertGreater(result["bogo_ops"]["cpu"], 0)
            self.assertGreater(result["bogo_ops"]["vm"], 0)
            self.assertEqual(stress.stress_ng(guest, "ipc", 1)["passed"], 4)
            pairs = stress.socket_pairs(guest, 1)
            self.assertEqual(pairs["fixed_writes"], 32768)
            self.assertGreater(pairs["streams"]["verified_bytes"], 0)

    def test_verified_io(self):
        with Box("stress", cpus=2, memory=512) as guest:
            result = stress.fio(guest, jobs=2, mib=8)
            self.assertEqual(sum(j["read"] for j in result["jobs"]), 16 << 20)
            data = stress.database(guest, transactions=50, workers=4)
            self.assertEqual(data["commits"], 200)
            guest.mark()
            stress.run(guest, "sqlite3 database 'DELETE FROM rows;' && rm guest.0.0")
            guest.rewind()
            guest.unmark()
            self.assertEqual(stress.run(guest, "test -s guest.0.0 && sqlite3 database "
                                        "'SELECT count(*) FROM rows; PRAGMA integrity_check;'"), "200\nok\n")


class StressAccounting(unittest.TestCase):
    # A worker can report success after an early termination. Validate both
    # clocks, the full dispatch table and nonzero metrics independently.
    SAMPLE = """stress-ng: info:  [91] dispatching hogs: 1 clone, 1 sigq
stress-ng: metrc: [91] clone 102 2.00 2.00
stress-ng: metrc: [91] sigq 345 2.00 2.00
stress-ng: info:  [91] skipped: 0
stress-ng: info:  [91] passed: 2: clone (1) sigq (1)
stress-ng: info:  [91] failed: 0
stress-ng: info:  [91] metrics untrustworthy: 0
stress-ng: info:  [91] successful run completed in 2.01 secs
"""

    def test_validate_run(self):
        self.assertEqual(stress.stress_result(self.SAMPLE, 2, 2.05)["passed"], 2)
        for before, after in (("2.01 secs", "0.91 secs"), ("1 clone", "2 clone"),
                              ("sigq 345", "sigq 0"), ("sigq (1)", ""),
                              ("failed: 0","failed: 1"),
                              ("passed: 2", "stress-ng: fail: reset\npassed: 2"),
                              ("passed:", "finished prematurely\npassed:")):
            with self.subTest(condition=after), self.assertRaises(RuntimeError):
                stress.stress_result(self.SAMPLE.replace(before, after), 2, 2.05)
        with self.assertRaises(RuntimeError):
            stress.stress_result(self.SAMPLE, 2, 0.8)
