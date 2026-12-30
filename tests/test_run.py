"""The run command, image variables and the saved boot state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

from bloodbox import Box, ToolError

ROOT = Path(__file__).resolve().parents[1]


def run(*args, data=None, **env):
    return subprocess.run([str(ROOT / "bloodbox"), "run", *args], input=data, capture_output=True,
                          env=dict(os.environ, **env), timeout=60)


@unittest.skipUnless(sys.platform == "linux", "Linux command")
class Run(unittest.TestCase):
    def test_streams_code_and_options(self):
        r = run("alpine", "echo out; echo err >&2; exit 7")
        self.assertEqual((r.stdout, r.stderr, r.returncode), (b"out\n", b"err\n", 7))
        r = run("--memory", "128", "--env=A=b=c", "--env", "B=x  y", "alpine",
                'printf "%s,%s," "$A" "$B"; awk "/MemTotal/{print (\\$2>90000)}" /proc/meminfo')
        self.assertEqual((r.stdout, r.returncode), (b"b=c,x  y,1\n", 0), r.stderr)
        r = run("alpine", "--", "printf", "%s|", "a b", "", "$HOME")
        self.assertEqual(r.stdout, b"a b||$HOME|")
        self.assertEqual(run("alpine", "--", "missing-program").returncode, 127)
        for bad in (["alpine"], ["--memory", "alpine", "true"], ["--bogus", "1", "alpine", "true"],
                    ["--env", "novalue", "alpine", "true"], ["--timeout", "x", "alpine", "true"]):
            self.assertEqual(run(*bad).returncode, 2, bad)

    def test_large_binary_pipe_and_descendants(self):
        data = os.urandom(3 << 20)
        r = run("-i", "alpine", "cat", data=data)
        self.assertEqual((r.stdout == data, r.returncode), (True, 0), r.stderr)
        start = time.monotonic()
        self.assertEqual(run("alpine", "sleep 60 & echo bg").stdout, b"bg\n")
        r = run("--timeout", "1", "alpine", "echo first; sleep 60")
        self.assertEqual((r.stdout, r.returncode), (b"first\n", 124))
        self.assertLess(time.monotonic() - start, 8)

    def test_output_is_live_and_a_closed_pipe_ends_the_vm(self):
        p = subprocess.Popen([str(ROOT / "bloodbox"), "run", "alpine", "echo now; sleep 40; echo late"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        start = time.monotonic()
        self.assertEqual(p.stdout.readline(), b"now\n")
        p.stdout.close()
        p.wait(10)
        self.assertLess(time.monotonic() - start, 10)


@unittest.skipUnless(sys.platform == "linux", "Linux boot state")
class BootState(unittest.TestCase):
    def test_equivalent_and_private(self):
        path = ROOT / "state/.boot.alpine.67.1"
        path.unlink(missing_ok=True)
        self.addCleanup(path.unlink, missing_ok=True)
        with Box(memory=67) as first, Box(memory=67) as second, Box(memory=67, boot="cold") as cold, \
                Box(memory=67, page_policy="small") as small:
            # The constructor does not wait for the boot. These VMs may all save
            # the file, and a later one briefly removes it.
            for vm in (first, second, small):
                vm.checked("exec", cmd="true")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            values = set()
            for vm in (first, second, cold, small):
                # A saved boot is a fresh VM in every other respect.
                self.assertNotEqual(vm.info()["page_policy"], "cow")
                self.assertEqual(vm.exec("ls -A")["stdout"], "")
                with self.assertRaises(ToolError):
                    vm.rewind()
                values.add(vm.exec("head -c 32 /dev/urandom | sha256sum; cat /proc/sys/kernel/random/uuid")["stdout"])
                self.assertLess(abs(int(vm.exec("date +%s")["stdout"]) - time.time()), 3)
            self.assertEqual(len(values), 4)
            first.write("x", "one")
            self.assertFalse(second.exec("test -e x")["ok"])
        self.assertEqual(Box.__init__.__kwdefaults__["boot"], "auto")

    def test_saved_boot_has_no_long_runs_of_zeroes(self):
        path = ROOT / "state/.boot.ubuntu.69.1"
        path.unlink(missing_ok=True)
        self.addCleanup(path.unlink, missing_ok=True)
        with Box("ubuntu", memory=69) as vm:
            vm.checked("exec", cmd="true")
        with path.open("rb") as f:
            at, longest = 256 << 10, 0  # RAM follows the header
            while at < (256 << 10) + (69 << 20):
                try:
                    at = os.lseek(f.fileno(), at, os.SEEK_DATA)
                except OSError:
                    break
                end, run = os.lseek(f.fileno(), at, os.SEEK_HOLE), 0
                for page in range(at, end, 4096):
                    run = 0 if any(os.pread(f.fileno(), 4096, page)) else run + 1
                    longest = max(longest, run)
                at = end
        self.assertLess(longest, 32)

    def test_memory_is_filled_for_the_second_command(self):
        def memory(vm):
            rows = Path(f"/proc/{vm.process.pid}/smaps_rollup").read_text().splitlines()
            return [int(line.split()[1]) / 1024 for line in rows if line.startswith(("Anonymous:", "AnonHugePages:"))]

        self.addCleanup((ROOT / "state/.boot.ubuntu.70.1").unlink, missing_ok=True)
        with Box("ubuntu", memory=70) as vm:
            vm.checked("exec", cmd="true")
        # A first command that takes long on a busy host fills the memory itself.
        for _ in range(20):
            vm = Box("ubuntu", memory=70)
            self.addCleanup(vm.close)
            vm.checked("exec", cmd="seq 5 >a")
            first, huge = memory(vm)
            if not huge:
                self.skipTest("the host has too few huge pages")
            if first < 22:
                break
            vm.close()
        else:
            self.skipTest("the host is too busy")
        with vm:
            for _ in range(3):
                self.assertEqual(vm.checked("exec", cmd="cat a | wc -l; sha256sum /bin/ls | wc -l")["stdout"], "5\n1\n")
            self.assertGreater(memory(vm)[0], first + 2)
            vm.mark()
            vm.write("a", "x")
            vm.rewind()
            self.assertEqual(vm.read("a"), "1\n2\n3\n4\n5\n")

    def test_damaged_or_stale_state_is_replaced(self):
        path = ROOT / "state/.boot.alpine.68.1"
        self.addCleanup(path.unlink, missing_ok=True)
        with Box(memory=68):
            pass
        for damage in (b"", b"garbage" * 4096, None):
            if damage is None:
                with path.open("r+b") as f:  # another artifact identity
                    f.seek(24)
                    f.write(b"\xff" * 64)
            else:
                path.write_bytes(damage)
            with Box(memory=68) as vm:
                self.assertEqual(vm.exec("echo ok")["stdout"], "ok\n")
        with Box(memory=68) as vm:
            self.assertEqual(vm.exec("echo ok")["stdout"], "ok\n")


class ImageEnvironment(unittest.TestCase):
    def convert(self, env):
        return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/image-env.py")], capture_output=True,
                              input=json.dumps({"config": {"Env": env}}).encode())

    def test_filter(self):
        r = self.convert(["PATH=/a:/b", "HOME=/root", "USER=x", "EMPTY=", "V=1=2"])
        self.assertEqual(r.stdout, b"PATH=/a:/b\0EMPTY=\0V=1=2\0")
        for bad in (["novalue"], ["A-B=1"], ["A=x\0y"], [f"V{i}=1" for i in range(65)], ["A=" + "x" * 17000]):
            self.assertNotEqual(self.convert(bad).returncode, 0)

    @unittest.skipUnless((ROOT / "build/golang.sqfs").exists(), "scripts/dev-images.sh golang")
    def test_toolchain(self):
        with Box("golang", memory=256) as vm:
            if not vm.exec("test -e /.bloodbox-env")["ok"]:
                self.skipTest("image predates variables")
            self.assertIn("go version", vm.exec("go version")["stdout"])
            self.assertIn("go version", vm.exec(["go", "version"])["stdout"])
            r = vm.exec('echo "$GOPATH $HOME $USER $PATH"', env={"GOPATH": "/tmp/go", "PATH": "/bin"})
            self.assertEqual(r["stdout"], "/tmp/go /workspace agent /bin\n")
            self.assertEqual(vm.shell("echo $GOPATH")["stdout"], "/go\n")


if __name__ == "__main__":
    unittest.main()
