"""Some nested Intel hosts refuse a VM entry for a while, then accept it."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Box, ROOT


@unittest.skipUnless(sys.platform == "linux", "KVM")
class EntryFailure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        where = tempfile.TemporaryDirectory()
        cls.addClassCleanup(where.cleanup)
        cls.library = Path(where.name) / "entry.so"
        subprocess.run(["cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
                        ROOT / "tests/entry_failure.c", "-o", cls.library], check=True)

    def refuse(self, **options):
        # The SDK starts the controller with an empty environment.
        start = subprocess.Popen

        def popen(command, **args):
            if command[0] == "build/bloodbox":
                args["env"] = {**args["env"], "LD_PRELOAD": str(self.library), **options}
            return start(command, **args)
        return patch("bloodbox.subprocess.Popen", popen)

    def test_repeated_entry_changes_nothing(self):
        cpus = [1, 4] if (ROOT / "build/vmlinux-smp").exists() else [1]
        for n in cpus:
            with self.subTest(cpus=n), self.refuse(ENTRY_EVERY="3", ENTRY_TIMES="4"), Box(cpus=n, memory=128) as vm:
                vm.write("data", b"0123456789abcdef" * 4096)
                expected = vm.checked("exec", cmd="sha256sum data")["stdout"]
                for i in range(20):
                    self.assertEqual(vm.checked("exec", cmd=f"echo {i}; sleep 0.01; sha256sum data")["stdout"],
                                     f"{i}\n{expected}")
                with vm.template(warmup="sha256sum data") as seed, seed.branch() as child:
                    self.assertEqual(child.checked("exec", cmd="sha256sum data")["stdout"], expected)
                self.assertFalse(vm.exec("sleep 5", timeout_ms=100)["ok"])

    def test_permanent_failure_is_reported(self):
        marker = ROOT / "state" / f"entry-{uuid.uuid4().hex}"
        with self.refuse(ENTRY_BROKEN=str(marker)), Box(memory=64) as vm:
            vm.write("token", "intact")
            marker.touch()
            try:
                began = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, "warmup failed because its disposable VM stopped"):
                    vm.template(warmup="cat token", timeout_ms=60000)
                self.assertLess(time.monotonic() - began, 30)
                with self.assertRaisesRegex(RuntimeError, "warmup timed out"):
                    vm.template(warmup="cat token", timeout_ms=100)
            finally:
                marker.unlink()
            # The original VM never noticed.
            self.assertEqual(vm.read("token"), "intact")
            with vm.template(warmup="cat token") as seed, seed.branch() as child:
                self.assertEqual(child.read("token"), "intact")


if __name__ == "__main__":
    unittest.main()
