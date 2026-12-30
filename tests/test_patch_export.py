"""Bring a workspace's edits back to the host as a reviewable patch."""
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile
import time
import unittest

from bloodbox import Snapshot
from tests.test_mcp_forks import Client

ROOT = Path(__file__).resolve().parents[1]


class PatchExport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "a.txt").write_text("one\ntwo\n")
        (self.repo / "gone").write_text("x\n")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "base")
        self.name = "patch-" + secrets.token_hex(6)
        subprocess.run([ROOT / "bloodbox", "pack", self.name, self.repo], check=True, capture_output=True)
        self.addCleanup((ROOT / f"build/workspaces/{self.name}.sqfs").unlink)
        self.patch = self.dir / "out.patch"

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout

    def run_box(self, *args):
        before = {s.name for s in Snapshot.list("alpine")}
        result = subprocess.run([ROOT / "bloodbox", "run", "--workspace", self.name, *args],
                                capture_output=True, text=True, timeout=60)
        self.assertFalse([n for n in {s.name for s in Snapshot.list("alpine")} - before
                          if n.startswith("patch-")])
        return result

    def test_run_writes_a_patch_git_can_apply(self):
        result = self.run_box("--patch", str(self.patch), "alpine",
                              "sed -i s/two/2/ a.txt; rm gone; printf new >b; echo out; exit 3")
        self.assertEqual((result.returncode, result.stdout), (3, "out\n"), result.stderr)
        self.assertEqual(self.patch.stat().st_mode & 0o777, 0o600)
        self.git("apply", str(self.patch))
        self.assertEqual((self.repo / "a.txt").read_text(), "one\n2\n")
        self.assertEqual((self.repo / "b").read_text(), "new")
        self.assertFalse((self.repo / "gone").exists())
        # An existing file is never replaced, and the command does not run.
        text = self.patch.read_text()
        self.assertEqual(self.run_box("--patch", str(self.patch), "alpine", "true").returncode, 2)
        self.assertEqual(self.patch.read_text(), text)
        late = self.dir / "late"
        result = self.run_box("--timeout", "1", "--patch", str(late), "alpine", "sleep 30")
        self.assertEqual(result.returncode, 124)
        self.assertFalse(late.exists())

    def test_run_can_keep_the_vm(self):
        name = "kept-" + secrets.token_hex(6)
        self.assertEqual(self.run_box("--save", name, "alpine", "echo hi >b; exit 4").returncode, 4)
        saved = [s for s in Snapshot.list("alpine") if s.name == name]
        self.assertEqual(len(saved), 1)
        try:
            with saved[0].branch() as vm:
                self.assertEqual(vm.read("b"), "hi\n")
            result = self.run_box("--save", name, "alpine", "true")
            self.assertEqual(result.returncode, 1)  # names are immutable
            self.assertIn("could not save", result.stderr)
        finally:
            saved[0].delete()
        self.assertEqual(self.run_box("--save", "../x", "alpine", "true").returncode, 2)

    def session(self, *options):
        os.environ["BLOODBOX_WORKSPACE"] = self.name
        try:
            return Client(*options, "--patch", str(self.patch)).__enter__()
        finally:
            del os.environ["BLOODBOX_WORKSPACE"]

    def test_mcp_session_leaves_a_patch(self):
        c = self.session()
        names = [t["name"] for t in c.wait(c.send("tools/list"))["result"]["tools"]]
        self.assertNotIn("fork", names)
        self.assertEqual(c.wait(c.start("fork"))["error"]["code"], -32602)
        c.tool("write", path="a.txt", data="changed\n")
        c.process.stdin.close()
        self.assertEqual(c.process.wait(15), 0)
        c.process.stdout.close()
        self.git("apply", "--check", str(self.patch))
        self.assertIn("+changed", self.patch.read_text())

    def test_adopted_copy_and_terminated_session(self):
        c = self.session("--forks", "1")
        c.tool("fork")
        c.tool("write", path="b", data="from the copy\n", vm=1)
        c.tool("adopt_fork", vm=1)
        c.start("exec", cmd="sleep 60")
        time.sleep(0.3)
        c.process.send_signal(signal.SIGTERM)
        self.assertEqual(c.process.wait(15), 0)
        c.process.stdin.close()
        c.process.stdout.close()
        self.assertIn("+from the copy", self.patch.read_text())


if __name__ == "__main__":
    unittest.main()
