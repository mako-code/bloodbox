"""Run the actual SDK and CLI snippets against local fixtures, never fixed user names."""
import json
import os
import re
import shlex
import shutil
import subprocess
import unittest
from uuid import uuid4

from bloodbox import ROOT, Snapshot, Volume, __version__


def examples(doc, language):
    source = (ROOT / doc).read_text()
    for match in re.finditer(r"^```" + language + r"\n(.*?)\n```$", source, re.M | re.S):
        yield source.count("\n", 0, match.start()) + 2, match[1]


def cli(*args, stdin=None, cwd=ROOT):
    return subprocess.run(args, input=stdin, cwd=cwd, timeout=90,
                          stdout=subprocess.PIPE, text=True, check=True).stdout


class Documentation(unittest.TestCase):
    def test_links(self):
        for doc in (*sorted(ROOT.glob("*.md")), *sorted((ROOT / "bench").glob("*.md")),
                    ROOT / "macos/README.md", ROOT / "macos/bench/results/README.md",
                    *sorted((ROOT / "docs").glob("*.md")), *sorted((ROOT / "bench/results").glob("*.md"))):
            source = doc.read_text()
            targets = re.findall(r"\[[^\]]+\]\(([^)#]+)", source)
            targets.extend(re.findall(r'(?:src|href)="([^"#]+)', source))
            for target in targets:
                if "://" not in target:
                    self.assertTrue((doc.parent / target).exists(), (doc, target))

    def test_readme_mcp(self):
        (_, source), = examples("README.md", "json")
        entry = json.loads(source)["mcpServers"]["bloodbox"]
        self.assertEqual(entry["command"], "/absolute/path/to/bloodbox")
        args = entry["args"]
        self.assertEqual(args[:3], ["mcp", "alpine", "--tools"])
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        program = 'echo "$(( $1 - $2 ))"\n'
        calls = [
            ("write", {"path": "add.sh", "data": program}),
            ("exec", {"cmd": "sh add.sh 7 3"}),
            ("patch", {"edits": [{"path": "add.sh", "old": " - ", "data": " + "}],
                       "check": "sh add.sh 7 3"}),
            ("trial", {"cmd": "echo temporary > add.sh && cat add.sh"}),
            ("read", {"path": "add.sh"}),
        ]
        for i, (name, arguments) in enumerate(calls, 3):
            requests.append({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                             "params": {"name": name, "arguments": arguments}})
        output = cli(ROOT / "bloodbox", *args, cwd=ROOT.parent,
                     stdin="".join(json.dumps(r) + "\n" for r in requests))
        rows = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([row["id"] for row in rows], list(range(1, 3 + len(calls))))
        self.assertEqual(rows[0]["result"]["serverInfo"], {"name": "bloodbox", "version": __version__})
        catalog = rows[1]["result"]["tools"]
        self.assertCountEqual([tool["name"] for tool in catalog], [name for name, _ in calls])
        expected = ["", "4\n", "10\n", "temporary\n", program.replace(" - ", " + ")]
        for row, stdout in zip(rows[2:], expected, strict=True):
            self.assertFalse(row["result"]["isError"], row)
            reply = json.loads(row["result"]["content"][0]["text"])
            self.assertEqual((reply["code"], reply.get("stdout", "")), (0, stdout))

    def test_cli_sessions(self):
        seen = set()
        for _, source in examples("docs/agents.md", "sh"):
            start, _, data = source.partition(" <<'JSON'\n")
            command = shlex.split(start)
            self.assertIn(command, [["./bloodbox", x, "alpine"] for x in ("serve", "mcp")])
            self.assertTrue(data.endswith("\nJSON"))
            rows = [json.loads(row) for row in cli(*command, stdin=data.removesuffix("JSON")).splitlines()]
            seen.add(command[1])
            if command[1] == "serve":
                self.assertEqual(len(rows), 5)
                self.assertEqual(rows[0]["stdout"], "ready")
                self.assertEqual(rows[1]["code"], 7)
                self.assertEqual(rows[1]["stderr"], "diagnostic\n")
                self.assertTrue(rows[2]["ok"])
                self.assertEqual(rows[3]["stdout"], "ell")
                self.assertEqual(rows[4]["scan"]["entries"][0]["path"], "note")
            else:
                self.assertEqual([r["id"] for r in rows], [1, 2, 3, 4])
                self.assertEqual(rows[0]["result"]["protocolVersion"], "2025-11-25")
                for row in rows[1:]:
                    self.assertFalse(row["result"]["isError"])
                for row, output in zip(rows[2:], ("candidate", "base"), strict=True):
                    self.assertEqual(json.loads(row["result"]["content"][0]["text"])["stdout"], output)
        self.assertEqual(seen, {"serve", "mcp"})

    def test_snapshot_cli(self):
        names = {key: "doc-" + uuid4().hex for key in ("saved", "another")}
        (_, source), = examples("docs/checkpoints.md", "sh")
        try:
            for line in source.splitlines():
                args = [names.get(arg, arg) for arg in shlex.split(line)]
                self.assertEqual(args[:2], ["./bloodbox", "snapshot"])
                response = cli(*args)
                if args[2] == "run":
                    self.assertIn("hello", response)
                if args[2] == "list":
                    for name in names.values():
                        self.assertIn(name, response)
            self.assertFalse(any(s.name in names.values() for s in Snapshot.list(image="alpine")))
        finally:
            for s in Snapshot.list(image="alpine"):
                if s.name in names.values():
                    s.delete()

    def test_python(self):
        count = 0
        for doc in ("README.md", "docs/agents.md", "docs/checkpoints.md", "docs/machines.md"):
            for lineno, source in examples(doc, "python"):
                with self.subTest(doc=doc, lineno=lineno):
                    if doc == "docs/machines.md" or "Volume.create(" in source or any(
                            '"' + name + '"' in source for name in ("node", "python", "typescript")):
                        if not os.environ.get("BLOODBOX_TEST_LARGE"):
                            continue
                    disk = None
                    if '"ubuntu-root"' in source:
                        disk = Volume.import_raw("doc-" + uuid4().hex, ROOT / "build/systems/ubuntu.ext4")
                        source = source.replace('"ubuntu-root"', repr(disk.name))
                    try:
                        exec(compile("\n" * (lineno - 1) + source, doc, "exec"), {})
                        count += 1
                    finally:
                        if disk is not None:
                            disk.delete()
        self.assertGreaterEqual(count, 9)

    @unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE"), "requires cloud images")
    def test_cloud_service(self):
        doc = "docs/cloud.md"
        line = 'profile = "debian13-cloud"'
        (lineno, source), = [(n, s) for n, s in examples(doc, "python") if line in s]
        for profile in ("debian13-cloud", "ubuntu2404-cloud"):
            with self.subTest(profile=profile):
                if not (ROOT/"build/systems"/(profile + ".raw")).is_file():
                    self.skipTest("run make cloud-images to provision " + profile)
                script = source.replace(line, f'profile = "{profile}"')
                exec(compile("\n" * (lineno - 1) + script, doc, "exec"), {})

    def test_javascript(self):
        for doc in ("docs/agents.md", "docs/checkpoints.md"):
            snippets = list(examples(doc, "js"))
            self.assertTrue(snippets, doc)
            for line, source in snippets:
                for program, args in (("node", ["--input-type=module", "-"]), ("bun", ["-"])):
                    if shutil.which(program):
                        with self.subTest(runtime=program, doc=doc, line=line):
                            cli(program, *args, stdin=source)
