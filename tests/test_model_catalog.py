"""Verify that MCP advertises and enforces the same operator-selected tools."""
import json
import os
import subprocess
import unittest
from uuid import uuid4

from bloodbox import Box, ROOT


def ask(*options):
    rows = [{"method":"initialize", "params":{}}, {"method":"tools/list"}]
    for name, args in (
            ("exec", {"cmd":"touch forbidden"}),
            ("write", {"path":"allowed","data":"hello"}),
            ("read", {"path":"allowed"}),
            ("mark", {}),
            ("read", {"path":"forbidden"}),
            ("read", {"path":"allowed","op":"exec"}),
            ("tools/list", {})):
        rows.append(dict(method="tools/call", params={"name":name, "arguments":args}))
    payload = "".join(json.dumps(dict(id=i, jsonrpc="2.0", **r)) + "\n" for i,r in enumerate(rows))
    out = subprocess.run([ROOT/"bloodbox","mcp","alpine",*options], input=payload, capture_output=True,
                         cwd=ROOT.parent, env={"PATH":os.environ["PATH"]}, text=True, timeout=30, check=True)
    return [json.loads(s) for s in out.stdout.splitlines()]


class Catalog(unittest.TestCase):
    def test_selected_tools(self):
        complete, selected = ask(), ask("--tools", "write,read")
        full = complete[1]["result"]["tools"]
        minimal = selected[1]["result"]["tools"]
        self.assertEqual(minimal, [t for t in full if t["name"] in ("read","write")])
        self.assertEqual(len(minimal), 2)
        self.assertLess(len(json.dumps(minimal)), len(json.dumps(full))//10)
        self.assertEqual([r["id"] for r in selected], list(range(9)))
        for i in [2,5,7,8]:
            self.assertEqual(selected[i]["error"]["code"], -32602)
        self.assertFalse(selected[3]["result"]["isError"])
        self.assertEqual(json.loads(selected[4]["result"]["content"][0]["text"])["stdout"], "hello")
        self.assertTrue(selected[6]["result"]["isError"])

    def test_selection_persists_on_boot_from_a_checkpoint(self):
        tag = "mcp-" + uuid4().hex
        with Box() as vm:
            vm.write("allowed", "parent")
            vm.snapshot(tag)
            self.addCleanup(next(s for s in vm.snapshots() if s.name == tag).delete)
        selected = ask(tag, "--tools", "read")
        self.assertEqual([t["name"] for t in selected[1]["result"]["tools"]], ["read"])
        self.assertEqual(selected[3]["error"]["code"], -32602)
        self.assertEqual(json.loads(selected[4]["result"]["content"][0]["text"])["stdout"], "parent")

    def test_invalid_is_closed(self):
        for names in ("", "read,read", "exec,read,", ",read", "read,,write", "read, write", "shell ",
                      "no-such-tool", "*", "snapshot", "step", "mutation", "exec,restore", "read,"*300):
            with self.subTest(names=names[:96]):
                p = subprocess.run([ROOT/"bloodbox","mcp","alpine","--tools", names],
                                   input="{}\n", text=True, capture_output=True, timeout=10)
                self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
                self.assertIn("--tools", p.stderr)
