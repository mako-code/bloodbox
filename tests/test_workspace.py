"""Private project images, Git import and live checkpoint compatibility."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from bloodbox import Box, ROOT


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir=ROOT / "build")
        self.addCleanup(tree.cleanup)
        self.repo = Path(tree.name)
        self.name = "work-" + uuid.uuid4().hex
        self.disk = ROOT / f"build/workspaces/{self.name}.sqfs"
        self.addCleanup(self.disk.unlink, missing_ok=True)
        (self.repo / "src").mkdir()
        self.source = self.repo / "src/run"
        self.source.write_text("#!/bin/sh\necho original\n")
        self.source.chmod(0o755)
        (self.repo / "src/other").write_bytes(b"data")
        (self.repo / "link").symlink_to("src/run")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost",
             "-c", "commit.gpgsign=false", *args], cwd=self.repo, text=True).strip()

    def pack(self, *args):
        return subprocess.run([ROOT/"bloodbox", "pack", self.name, *args],
                              cwd=self.repo, text=True, capture_output=True, check=True)

    def test_import_revision(self):
        self.git("init", "-q")
        self.git("add", "src", "link")
        self.git("commit", "-qm", "first")
        revision = self.git("rev-parse", "HEAD")
        self.source.write_text("#!/bin/sh\necho modified")
        self.git("commit", "-qam", "second")
        (self.repo / "untracked").touch()
        self.assertIn(revision, self.pack(".", revision).stdout)
        with Box(workspace=self.name) as origin:
            info = json.loads(origin.checked("info")["stdout"])
            self.assertEqual(info["project"], self.name)
            check = 'test ! -e .git && test ! -e untracked && ./link'
            self.assertEqual(origin.checked("exec", cmd=check)["stdout"], "original\n")
            self.assertFalse(origin.call("read", path="link")["ok"])
            origin.edit("src/run", "original", "parent")
            with origin.fork() as child:
                child.edit("src/run", "parent", "child")
                child.checked("exec", cmd="rm src/other; touch new")
                self.assertEqual(child.exec(["./src/run"])["stdout"], "child\n")
                self.assertEqual(origin.exec(["./src/run"])["stdout"], "parent\n")
                child.rewind()
                self.assertEqual(child.read("src/other"), "data")
                self.assertEqual(child.exec(["./src/run"])["stdout"], "parent\n")
                self.assertFalse(child.call("read", path="new")["ok"])
        self.assertEqual(self.source.read_text(), "#!/bin/sh\necho modified")
        with Box("ubuntu", workspace=self.name) as independent:
            self.assertEqual(independent.exec(["./src/run"])["stdout"], "original\n")

    def test_latest_image_does_not_replace_snapshot_base(self):
        self.pack("--directory", ".")
        tag = "test"
        with Box(workspace=self.name) as box:
            box.write("change", "persisted")
            box.snapshot(tag)
            try:
                with Box(workspace=self.name, snapshot=tag) as child:
                    self.assertEqual(child.read("change"), "persisted")
                self.source.write_text("new base")
                self.pack("--directory", ".")
                self.assertFalse(box.call("restore", name=tag)["ok"])
                self.assertIn("original", box.read("src/run"))
                # The old VM's saved RAM must keep its original disk identity.
                box.snapshot("late")
                with Box(workspace=self.name) as new:
                    self.assertEqual(new.read("src/run"), "new base")
                    self.assertFalse(new.call("restore", name="late")["ok"])
                    self.assertFalse(new.call("read", path="change")["ok"])
            finally:
                box.call("delete", name=tag)
                box.call("delete", name="late")

    def test_invalid_project_does_not_boot_empty(self):
        for name in (self.name, "../missing"):
            result = subprocess.run([ROOT/"bloodbox", "run", "alpine", "printf ran"],
                                    env={"BLOODBOX_WORKSPACE": name}, capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
        with self.assertRaises(subprocess.CalledProcessError):
            self.pack("--directory", ROOT)
