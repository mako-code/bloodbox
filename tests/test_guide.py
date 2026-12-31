"""Run every example in docs/. A comment above a block describes what it needs.

Blocks that import nothing from bloodbox are fragments and get an open Box named vm.
Output is checked where a line ends in "# => text" or "// => text".

<!-- vm: "python", memory=256 -->  arguments of the Box for a fragment
<!-- needs: smp python -->         skip the block without these optional builds
<!-- skip: reason -->              never run the block
<!-- run: text -->                 run a shell block and expect the text in its output

A volume named "ubuntu-root" in an example is a fresh copy of the Ubuntu test disk.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from bloodbox import ROOT, Volume

DOCS = ROOT / "docs"
# test_examples runs the cloud examples on real fixtures. api.md only has signatures.
ELSEWHERE = {"api.md", "cloud.md"}
BUILDS = {
    "compat": "build/kernels/ubuntu/.built", "containers": "build/docker.sqfs",
    "link": "build/vmlinux-link", "node": "build/node.sqfs", "python": "build/python.sqfs",
    "smp": "build/vmlinux-smp", "storage": "build/vmlinux-storage",
    "systems": "build/systems/ubuntu.ext4", "templates": "build/bbtemplates.node",
    "typescript": "build/typescript.sqfs", "gcc": "build/gcc.sqfs", "direct": "build/vmlinux-direct",
}
FRAGMENT = """from bloodbox import *
import atexit
vm = Box({options})
atexit.register(vm.close)
{body}
"""
JS_FRAGMENT = """import {{ Box, System, ToolError }} from "./sdk/bloodbox.mjs"
const vm = await Box.open({options})
try {{
{body}
}} finally {{ await vm.close() }}
"""


def blocks(path):
    """Yield (line, language, directives, source) of each fenced block."""
    directives, lines = {}, path.read_text().split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if match := re.fullmatch(r"<!-- (vm|needs|skip|run): (.*) -->", line):
            directives[match[1]] = match[2]
        elif match := re.fullmatch(r"```(\w*)", line):
            start = i + 1
            while lines[i + 1] != "```":
                i += 1
            i += 1
            yield start + 1, match[1], directives, "\n".join(lines[start:i])
            directives = {}
        elif line:
            directives = {}
        i += 1


def missing(directives):  # the reason to skip a block, if any
    for name in directives.get("needs", "").split():
        if name == "limits":
            if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") or not shutil.which("systemd-run"):
                return "a systemd user session"
        elif name == "network":
            if not os.environ.get("BLOODBOX_TEST_NETWORK"):
                return "BLOODBOX_TEST_NETWORK=1"
        elif not (ROOT / BUILDS[name]).exists():
            return name
    return None


def python(source, directives):
    source = re.sub(r"^(\s*)print\((.*)\)  # => (.*)$",
                    lambda m: f"{m[1]}__import__('test_guide').expect({m[3]!r}, {m[2]})", source, flags=re.M)
    if re.search(r"\bvm\b", source) and not re.search(r"\bas vm\b|^vm = ", source, re.M):
        source = FRAGMENT.format(options=directives.get("vm", ""), body=source)
    elif not re.search(r"^from bloodbox import", source, re.M):
        source = "from bloodbox import *\n" + source
    return [sys.executable, "-c", source]


def javascript(source, directives):
    source = re.sub(r"^(\s*)console\.log\((.*)\)  // => (.*)$",
                    lambda m: f"{m[1]}__expect({json.dumps(m[3])}, {m[2]})", source, flags=re.M)
    if "sdk/bloodbox.mjs" not in source:
        source = JS_FRAGMENT.format(options=directives.get("vm", '"alpine"'), body=source)
    helper = ("function __expect(want, ...got) { const text = got.map(String).join(' ').trimEnd()\n"
              "  if (text !== want) throw new Error(`expected ${want}, got ${text}`) }\n")
    return ["node", "--input-type=module", "-e", source + "\n" + helper]


def expect(want, *got):
    text = " ".join(str(value) for value in got).rstrip("\n")
    if text != want:
        raise AssertionError(f"expected {want!r}, got {text!r}")


@unittest.skipUnless(sys.platform == "linux", "the guide describes the Linux build")
class Guide(unittest.TestCase):
    def test_examples(self):
        only = os.environ.get("BLOODBOX_TEST_PAGES", "").split()
        work = []
        for path in sorted(DOCS.glob("*.md")):
            if path.name in ELSEWHERE or (only and path.stem not in only):
                continue
            for line, language, directives, source in blocks(path):
                name = f"{path.name}:{line}"
                self.assertFalse(language in ("python", "js") and not source.strip(), name)
                if "skip" in directives:
                    continue
                if language == "python":
                    work.append((name, directives, python(source, directives), None))
                elif language == "js" and shutil.which("node"):
                    work.append((name, directives, javascript(source, directives), None))
                elif language == "sh" and "run" in directives:
                    work.append((name, directives, ["bash", "-ec", source], directives["run"]))

        def run(job):
            name, directives, command, want = job
            if lack := missing(directives):
                return name, None, lack
            environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))))
            disk = None
            if '"ubuntu-root"' in command[-1]:
                disk = Volume.import_raw("doc-" + uuid4().hex, ROOT / "build/systems/ubuntu.ext4")
                command[-1] = command[-1].replace("ubuntu-root", disk.name)
            try:
                done = subprocess.run(command, cwd=ROOT, env=environment, timeout=180, text=True,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except subprocess.TimeoutExpired:
                return name, False, "timed out"
            finally:
                if disk:
                    disk.delete()
            passed = done.returncode == 0 and (want is None or want in done.stdout)
            return name, passed, done.stdout[-600:] + done.stderr[-1500:]

        # A few at a time: some examples start several VMs.
        with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            for name, passed, detail in pool.map(run, work):
                with self.subTest(example=name):
                    if passed is None:
                        self.skipTest("needs " + detail)
                    self.assertTrue(passed, detail)
