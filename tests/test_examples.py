"""Check links, the README and the pages whose examples need special fixtures. test_guide runs the rest."""
import json
import os
import re
import shlex
import subprocess
import sys
import unittest
from uuid import uuid4

from bloodbox import ROOT, Snapshot, __version__

sys.path.insert(0, str(ROOT / "scripts"))
import docs  # noqa: E402


def examples(doc, language):
    source = (ROOT / doc).read_text()
    for match in re.finditer(r"^```" + language + r"\n(.*?)\n```$", source, re.M | re.S):
        yield source.count("\n", 0, match.start()) + 2, match[1]


def cli(*args, stdin=None, cwd=ROOT):
    return subprocess.run(args, input=stdin, cwd=cwd, timeout=90,
                          stdout=subprocess.PIPE, text=True, check=True).stdout


class Documentation(unittest.TestCase):
    def test_generated_parts(self):
        check = subprocess.run([sys.executable, ROOT / "scripts/docs.py", "--check"], stdout=subprocess.PIPE, text=True)
        self.assertEqual((check.returncode, check.stdout), (0, ""))

    def test_links(self):
        anchors = {}
        for doc in (*sorted(ROOT.glob("*.md")), *sorted((ROOT / "bench").glob("*.md")),
                    ROOT / "macos/README.md", ROOT / "macos/bench/results/README.md",
                    *sorted((ROOT / "docs").glob("*.md")), *sorted((ROOT / "bench/results").glob("*.md"))):
            source = re.sub(r"^```.*?^```$", "", doc.read_text(), flags=re.M | re.S)
            targets = re.findall(r"\[[^\]]+\]\(([^)\s]+)\)", source)
            targets.extend(re.findall(r'(?:src|srcset|href)="([^"]+)', source))
            for target in targets:
                if "://" in target:
                    continue
                path, _, fragment = target.partition("#")
                path = (doc.parent / path).resolve() if path else doc.resolve()
                self.assertTrue(path.exists(), (doc, target))
                if fragment and path.suffix == ".md":
                    if path not in anchors:
                        anchors[path] = {link for *_, link in docs.headings(path.read_text())}
                    self.assertIn(fragment, anchors[path], (doc, target))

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
        sessions = [source for doc in ("docs/protocol.md", "docs/mcp.md")
                    for _, source in examples(doc, "sh") if "<<'JSON'" in source]
        for source in sessions:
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
        saved, another = names = ["doc-" + uuid4().hex for _ in range(2)]

        def snapshot(*args):
            return cli(ROOT / "bloodbox", "snapshot", *args)
        try:
            snapshot("create", "alpine", saved, "--setup", "printf hello >greeting")
            snapshot("verify", "alpine", saved)
            self.assertIn("hello", snapshot("run", "alpine", saved, "cat greeting"))
            snapshot("clone", "alpine", saved, another, "--setup", "printf world >greeting")
            self.assertIn("+world", snapshot("diff", "alpine", another))
            listed = snapshot("list", "--image", "alpine")
            for name in names:
                self.assertIn(name, listed)
                snapshot("delete", "alpine", name)
            self.assertFalse(any(s.name in names for s in Snapshot.list(image="alpine")))
        finally:
            for s in Snapshot.list(image="alpine"):
                if s.name in names:
                    s.delete()

    def test_readme_python(self):
        snippets = list(examples("README.md", "python"))
        self.assertTrue(snippets)
        for lineno, source in snippets:
            with self.subTest(lineno=lineno):
                exec(compile("\n" * (lineno - 1) + source, "README.md", "exec"), {})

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
