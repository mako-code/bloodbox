"""Bounded in-guest repository tools. Unknown paths never leave the VM."""
import json
import subprocess
import unittest

from bloodbox import Box, ROOT, ToolError


class WorkspaceScan(unittest.TestCase):
    def test_find_and_search(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image) as box:
                self.assertEqual(box.find()["entries"], [])
                box.checked("exec", cmd="mkdir -p code/assets .hidden vendor; ln -s /etc jump; "
                            "ln -s code link; mkfifo blocked; mkdir 'dir with spaces'")
                box.write("code/file.py", "hello\nNeedle:\r\nλ🚀 needle needle\nNEEDLE")
                box.write("code/assets/words.txt", "needle")
                box.write(".hidden/file.py", "needle")
                box.write("dir with spaces/name with spaces.py", "needle")
                box.write("vendor/library.py", "needle")
                box.write("code/raw.bin", b"needle\xff\0")
                entries = {e["path"]: e for e in box.find(path=".")["entries"]}
                self.assertEqual(entries["link"]["kind"], "symlink")
                self.assertEqual(entries["blocked"]["kind"], "other")
                self.assertEqual(entries["code/file.py"]["kind"], "file")
                self.assertEqual(entries["code/raw.bin"]["size"], 8)
                self.assertNotIn(".hidden", entries)
                self.assertFalse(any(p.startswith("link/") or p.startswith("jump/") for p in entries))
                self.assertEqual(len(box.find("*.py", hidden=True)["entries"]), 4)
                self.assertEqual(len(box.find("*.py", exclude="vendor")["entries"]), 2)
                self.assertFalse(any("/" in r["path"] for r in box.find(depth=1)["entries"]))
                scan = box.search("needle", path="code", ignore_case=True)
                self.assertEqual(scan["skipped"], 1)
                self.assertEqual(len(scan["entries"]), 4)
                hits = box.search("needle", path="code", glob="*.py", ignore_case=True)["entries"]
                self.assertEqual([(h["line"], h["column"], h["text"]) for h in hits],
                                 [(2, 1, "Needle:"), (3, 8, "λ🚀 needle needle"), (4, 1, "NEEDLE")])
                self.assertEqual(len(box.search("needle", path="code", depth=1)["entries"]), 1)
                self.assertEqual(len(box.search("needle", hidden=True, exclude="vendor")["entries"]), 4)
                with self.assertRaises(ToolError):
                    box.search("needle", path="jump")
                with self.assertRaises(ToolError):
                    box.find(path="link/assets")
                self.assertEqual(box.read("code/assets/words.txt"), "needle")

    def test_pages_and_budgets(self):
        with Box(memory=96) as box:
            box.checked("exec", cmd="i=0; while [ $i -lt 600 ]; do printf '%s\\n' data >x$i; "
                        "i=$((i+1)); done; head -c 1048577 /dev/zero >large")
            for fn in (box.find, lambda **kw: box.search("data", **kw)):
                seen, offset = set(), 0
                while True:
                    scan = fn(glob="x*", max_results=83, limit=2000, offset=offset)
                    for e in scan["entries"]:
                        self.assertNotIn(e["path"], seen)
                        seen.add(e["path"])
                    if not scan["truncated"]:
                        break
                    self.assertEqual(scan["stopped"], "results")
                    self.assertGreater(scan["next_offset"], offset)
                    offset = scan["next_offset"]
                self.assertEqual(seen, {f"x{i}" for i in range(600)})
            self.assertEqual(box.search("missing")["skipped"], 1)
            self.assertEqual(len(box.find(max_results=512, limit=262144)["entries"]), 512)
            box.write("long", "🚀" * 1000 + "target" + "✔" * 2000)
            hit, = box.search("target", glob="long")["entries"]
            self.assertTrue(hit["clipped"])
            self.assertIn("target", hit["text"])
            self.assertNotIn("�", hit["text"])
            self.assertEqual(hit["column"], 4001)
            self.assertEqual(hit["text_offset"] + hit["text"].encode().index(b"target"), 4000)
            with self.assertRaisesRegex(ToolError, "increase limit"):
                box.search("target", glob="long", limit=64)
            for args in (dict(path="../"), dict(glob="a/b"), dict(depth=0), dict(depth=65),
                         dict(max_results=0), dict(max_results=513), dict(glob="\x00"),
                         dict(exclude="a/"*200), dict(offset=1000001)):
                self.assertFalse(box.call("find", **args)["ok"], args)
            for query in ("", "foo\nbar", "long"*128, "\x00"):
                self.assertFalse(box.call("search", query=query)["ok"])
            self.assertTrue(box.checked("ping")["ok"])

    def test_agent_undo(self):
        calls = [
            ("mark", None), ("write", {"path":"script", "data":"test anchor"}),
            ("find", {}), ("search", {"query":"anchor"}), ("mark", {}),
            ("rewind", {}), ("find", {}), ("unmark", {}), ("rewind", {}),
            ("mark", {"name":"scope"}), ("find", {"op":"stop"}),
            ("search", {}), ("find", {"glob":"*.txt", "query":"foo"})]
        requests = [dict(jsonrpc="2.0", id=0, method="initialize", params={})]
        for i, (name, args) in enumerate(calls, 1):
            params = {"name": name}
            if args is not None:
                params["arguments"] = args
            requests.append(dict(jsonrpc="2.0", id=i, method="tools/call", params=params))
        result = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=15, check=True,
                                input="".join(json.dumps(r)+"\n" for r in requests),
                                capture_output=True, text=True)
        replies = [json.loads(r) for r in result.stdout.splitlines()]
        self.assertEqual(len(replies), len(requests))
        for i in (1, 2, 3, 4, 6, 7, 8):
            self.assertFalse(replies[i]["result"]["isError"], replies[i])
        def scan(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])["scan"]["entries"]
        self.assertEqual(scan(3)[0]["path"], "script")
        self.assertEqual(scan(4)[0]["column"], 6)
        self.assertEqual(scan(7), [])
        for i in (5, 9):
            self.assertTrue(replies[i]["result"]["isError"])
        for i in (10, 11, 12, 13):
            self.assertEqual(replies[i]["error"]["code"], -32602)
