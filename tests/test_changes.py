"""Sparse in-guest changes and round-trip patch interoperability."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from bloodbox import AsyncBox, Box, ROOT, ToolError


class Changes(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(dir=ROOT/"build")
        self.addCleanup(tree.cleanup)
        self.repo = Path(tree.name)
        self.name = "delta-" + uuid.uuid4().hex
        self.addCleanup((ROOT/f"build/workspaces/{self.name}.sqfs").unlink, missing_ok=True)

    def git(self, *args, data=None):
        proc = subprocess.run(["git","-c","user.name=Test","-c","user.email=test@localhost",
                               "-c","commit.gpgsign=false","-c","core.autocrlf=false",*args],
                              cwd=self.repo, input=data, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def pack(self, algorithm="sha1"):
        self.git("init", "-q", "--object-format="+algorithm)
        self.git("add", "--all")
        self.git("commit", "-qm", "base")
        subprocess.run([ROOT/"bloodbox","pack",self.name,"."],cwd=self.repo,check=True,
                       capture_output=True)

    def test_patch_interoperability(self):
        base = self.repo
        for algo in ("sha1","sha256"):
            with self.subTest(algo=algo):
                self.repo = base/algo
                self.repo.mkdir()
                self.exercise(algo)

    def exercise(self, algo):
        root = self.repo
        unusual = 'hi "te\\st"\t\né🩸.txt'
        (root/unusual).write_bytes(b"abc\r\nlast")
        (root/"exec").write_text("echo first\n")
        (root/"empty").touch()
        (root/"binary").write_bytes(b"\0old")
        (root/"unchanged").write_bytes(b"\0old")
        (root/"target").symlink_to("exec")
        (root/"replace").write_bytes(b"regular")
        (root/"previous").mkdir()
        (root/"previous/sub").mkdir()
        (root/"previous/sub/stale").write_bytes(b"deleted")
        (root/"previous/same").write_text("again\n")
        (root/"folder").mkdir()
        (root/"folder/file").write_bytes(b"child")
        (root/"file").write_bytes(b"file")
        self.pack(algo)
        data = bytes(range(256))*2048+b"\0"
        with Box(workspace=self.name) as vm:
            self.assertEqual(vm.diff(), "")
            self.assertEqual(vm.changes()["inspected"], 0)
            vm.mark()
            vm.write(unusual, "changed\r\nlast")
            vm.put("binary", data)
            vm.write("new.bin", b"a\xffb")
            vm.write("unchanged", b"\0old")
            vm.checked("exec",cmd="set -e; chmod +x exec; rm empty; touch added; rm target replace; "
                       "ln -s ./binary target; ln -s ./exec replace; "
                       "mode=$(stat -c %a previous/same); rm -rf previous folder file; mkdir previous file; echo again > previous/same; "
                       "chmod $mode previous/same; printf new >previous/new; echo fold >folder; touch file/add; echo dot >.dot")
            self.assertEqual(vm.original("binary",binary=True), b"\0old")
            self.assertEqual(vm.original("empty"), "")
            self.assertEqual(vm.readlink("target"), "./binary")
            self.assertEqual(vm.readlink("target",original=True), "exec")
            with self.assertRaises(ToolError):
                vm.original("target")
            self.assertEqual(vm.original("folder/file"), "child")
            page = vm.changes(max_results=2)
            names = []
            while True:
                names += [p["path"] for p in page["entries"]]
                if not page["truncated"]:
                    break
                page = vm.changes(max_results=2, offset=page["next_offset"])
            self.assertEqual(len(names),len(set(names)))
            self.assertEqual(set(names),{x["path"] for x in vm.changes()["entries"]})
            self.assertIn("previous/sub/stale",names)
            self.assertNotIn("previous/same",names)
            self.assertNotIn("unchanged",names)
            self.assertIn(".dot",names)
            with self.assertRaisesRegex(ValueError,"max_bytes"):
                vm.export_changes(max_bytes=100)
            with self.assertRaisesRegex(ValueError,"max_files"):
                vm.export_changes(max_files=1)
            changes = vm.export_changes()
            with vm.fork() as child:
                self.assertEqual(child.export_changes(),changes)
                child.write("isolated","new")
                self.assertNotEqual(child.export_changes(),changes)
                child.rewind()
                self.assertEqual(child.export_changes(),changes)
            vm.rewind()
            self.assertFalse(vm.changes()["entries"])
            self.assertEqual(vm.read("binary",binary=True), b"\0old")
        patch = changes.diff(object_format=algo).encode()
        self.assertIn(b"GIT binary patch",patch)
        self.assertIn(b"\\ No newline at end of file",patch)
        self.assertTrue(all(b"\0" not in line for line in patch.splitlines()))
        self.git("apply","--check","--index","-",data=patch)
        self.git("apply","--index","-",data=patch)
        self.assertEqual((root/unusual).read_bytes(),b"changed\r\nlast")
        self.assertEqual((root/"binary").read_bytes(),data)
        self.assertEqual((root/"new.bin").read_bytes(),b"a\xffb")
        self.assertTrue((root/"exec").stat().st_mode & 0o100)
        self.assertEqual(os.readlink(root/"replace"),"./exec")
        self.assertEqual(os.readlink(root/"target"),"./binary")
        self.assertFalse((root/"previous/sub").exists())
        self.assertTrue((root/"file/add").is_file())
        self.assertTrue((root/"folder").is_file())
        self.assertTrue((root/"added").is_file())
        self.assertFalse((root/"empty").exists())
        self.git("apply","--index","-",data=changes.reverse().diff(object_format=algo).encode())
        self.assertEqual(self.git("status","--porcelain"),b"")

    def test_empty_base_and_special_files(self):
        with Box() as vm:
            vm.checked("exec", cmd="mkdir -p a/b .git; touch a/b/file .git/config; mkfifo fifo")
            with self.assertRaisesRegex(ValueError, "special file"):
                vm.diff()
            vm.checked("exec",cmd="rm fifo")
            self.assertEqual([x.path for x in vm.export_changes().files],["a/b/file"])
            self.assertEqual(vm.changes("*.py")["entries"],[])
            self.assertGreater(vm.changes(depth=1)["skipped"],0)
            self.assertFalse(vm.call("changes",path="a")["ok"])
            self.assertFalse(vm.call("original",path="../no")["ok"])
            self.assertFalse(vm.call("readlink",path="a/b/file")["ok"])
            self.assertFalse(vm.call("original_link",path="a/b/file")["ok"])

    def test_snapshot_diff(self):
        source = self.repo / "file"
        source.write_bytes(b"untouched\r\n")
        self.pack()
        with Box("ubuntu", workspace=self.name) as vm:
            vm.write("file", b"edited\r\n")
            vm.write("excluded", b"x")
            changes = vm.export_changes(glob="file")
            vm.snapshot("review")
            try:
                args = [ROOT / "bloodbox", "snapshot", "diff", "ubuntu", "review",
                        "--workspace", self.name, "--glob", "file"]
                self.assertEqual(subprocess.check_output(args), changes.diff().encode())
                self.assertEqual(subprocess.check_output([*args, "--reverse"]),
                                 changes.reverse().diff().encode())
                failed = subprocess.run([*args, "--max-bytes", "2"], capture_output=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn(b"max_bytes", failed.stderr)
                self.assertEqual(failed.stdout, b"")
                self.assertEqual(source.read_bytes(), b"untouched\r\n")
            finally:
                vm.delete("review")

    def test_async_and_mcp(self):
        (self.repo/"input").write_text("before\n")
        self.pack()
        async def change():
            async with AsyncBox(workspace=self.name) as vm:
                await vm.write("input","after\n")
                self.assertEqual((await vm.changes())["entries"][0]["change"],"modified")
                self.assertEqual(await vm.original("input"), "before\n")
                return await vm.diff()
        self.assertIn("-before\n+after\n", asyncio.run(change()))
        calls = [dict(method="initialize")]
        for op, args in [("write",{"path":"input","data":"edited"}),("changes",{}),
                         ("original",{"path":"input"}),("changes",{"op":"exec"})]:
            calls.append(dict(method="tools/call",params={"name":op,"arguments":args}))
        data = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=20,
                              input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n"
                                            for i,q in enumerate(calls)), text=True, capture_output=True,
                              check=True, env={**os.environ,"BLOODBOX_WORKSPACE":self.name})
        items = [json.loads(l) for l in data.stdout.splitlines()]
        self.assertIn("modified",items[2]["result"]["content"][0]["text"])
        self.assertEqual(json.loads(items[3]["result"]["content"][0]["text"])["stdout"],"before\n")
        self.assertEqual(items[4]["error"]["code"],-32602)
