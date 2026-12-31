"""Optional host limits around one VM process."""
from pathlib import Path
import shutil
import subprocess
import unittest

from bloodbox import Box

ROOT = Path(__file__).resolve().parents[1]
READY = shutil.which("systemd-run") and subprocess.run(
    ["systemd-run", "--user", "--scope", "--quiet", "true"], capture_output=True).returncode == 0


def scope(vm):
    path = Path(f"/proc/{vm.process.pid}/cgroup").read_text().split(":", 2)[2].strip()
    base = Path("/sys/fs/cgroup" + path)
    return base, (base / "cpu.max").read_text().split(), (base / "memory.max").read_text().strip()


class Limits(unittest.TestCase):
    def test_rejects_unclear_limits(self):
        for bad in ({}, {"cpu": 1}, {"cpus": 0}, {"cpus": True}, {"memory": 1.5}, {"memory": 8}, 3,
                    {"cpus": float("nan")}, {"cpus": None}):
            with self.subTest(bad), self.assertRaises(ValueError):
                Box("alpine", limits=bad)

    @unittest.skipUnless(READY, "needs a systemd user session")
    def test_limits_follow_branches_and_leave_nothing_behind(self):
        with Box("alpine", limits={"cpus": 0.5, "memory": 256}) as vm:
            self.assertEqual(vm.exec("echo ok")["stdout"], "ok\n")
            base, cpu, memory = scope(vm)
            self.assertEqual(int(cpu[0]) / int(cpu[1]), 0.5)
            self.assertEqual(memory, str(256 << 20))
            with vm.fork() as other:
                self.assertEqual(other.exec("echo ok")["stdout"], "ok\n")
                second, cpu, memory = scope(other)
                self.assertNotEqual(base, second)
                self.assertEqual(memory, str(256 << 20))
        subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True)
        self.assertFalse(base.exists())

    @unittest.skipUnless(READY, "needs a systemd user session")
    def test_memory_limit_ends_only_this_vm(self):
        with Box("alpine", memory=256, limits={"memory": 96}) as vm, Box("alpine") as other:
            # Memory prepared for nothing could reach the limit.
            self.assertFalse(vm.info()["ram_readahead"])
            with self.assertRaises(RuntimeError):
                vm.exec("dd if=/dev/urandom of=/dev/shm/x bs=1M count=200 2>/dev/null || dd if=/dev/urandom of=/workspace/x bs=1M count=200")
                vm.exec("true")
            self.assertEqual(other.exec("echo ok")["stdout"], "ok\n")

    @unittest.skipUnless(READY, "needs a systemd user session")
    def test_command_line(self):
        def run(*args):
            return subprocess.run([ROOT / "bloodbox", "run", *args], capture_output=True, text=True, timeout=60)
        result = run("--limit-cpus", "0.5", "--limit-memory=200", "alpine", "echo ok; exit 3")
        self.assertEqual((result.stdout, result.returncode), ("ok\n", 3), result.stderr)
        self.assertEqual(run("--limit-memory", "x", "alpine", "true").returncode, 2)


if __name__ == "__main__":
    unittest.main()
