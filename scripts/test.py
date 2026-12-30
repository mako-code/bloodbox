#!/usr/bin/env python3
"""Run the test suites in parallel, each worker on its own copy of the tree.

Tests publish images under build/ and checkpoints under state/. Workers never
share either directory. The copies use reflinks and are removed at the end.
Only the last lines of a failing group are printed. Complete logs are kept in
build/test-logs.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "build/test-logs"
TIMES = LOGS / "times.json"
SPLIT = 20  # seconds


def groups(patterns, suites, times):
    """One group per Python test class or JavaScript file. Split slow classes into single tests."""
    found = []
    if "python" in suites:
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            known = {}  # test names by class, for base classes in the same file
            for node in ast.parse(path.read_text()).body:
                if not isinstance(node, ast.ClassDef):
                    continue
                tests = [f.name for f in node.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and f.name.startswith("test")]
                for base in node.bases:
                    tests += [t for t in known.get(getattr(base, "id", None), []) if t not in tests]
                known[node.name] = tests
                name = f"{path.stem}.{node.name}"
                parts = [f"{name}.{test}" for test in tests]
                if not tests:
                    continue
                if max(times.get(name, 0), sum(times.get(p, 0) for p in parts)) < SPLIT:
                    parts = [name]
                for part in parts:
                    found.append((part, [sys.executable, "-m", "unittest", "-v", part]))
    for suite, command in (("node", ["node", "--test"]), ("bun", ["bun", "test", "--timeout", "60000"])):
        if suite in suites:
            for path in sorted((ROOT / "tests").glob("*.test.mjs")):
                found.append((f"{suite}:{path.name}", [*command, f"./tests/{path.name}"]))
    return [g for g in found if not patterns or any(re.search(p, g[0]) for p in patterns)]


def checkout(where, host=None):
    where.mkdir(mode=0o700)
    (where / "state").mkdir(mode=0o700)
    names = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                           check=True, capture_output=True).stdout.decode().split("\0")
    for name in filter(None, names):
        source, target = ROOT / name, where / name
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    (where / ".tools").symlink_to(ROOT / ".tools")
    (where / "build").mkdir(mode=0o700)
    entries = [str(p) for p in (ROOT / "build").iterdir() if p != LOGS]
    subprocess.run(["cp", "-a", "--reflink=always", *entries, str(where / "build")], check=True)
    if host:
        shutil.copy2(host, where / "build/bloodbox")


def counts(text):
    ran = sum(int(n) for n in re.findall(r"^Ran (\d+) tests? in", text, re.M))
    skipped = sum(int(n) for n in re.findall(r"skipped=(\d+)", text))
    ran += sum(int(n) for n in re.findall(r"^. tests (\d+)$", text, re.M))
    skipped += sum(int(n) for n in re.findall(r"^. skipped (\d+)$", text, re.M))
    ran += sum(int(n) for n in re.findall(r"^Ran (\d+) tests? across", text, re.M))
    return ran, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("patterns", nargs="*", help="regular expressions for test classes or files")
    # More workers starve nested guests until their watchdogs fire.
    parser.add_argument("--jobs", type=int, default=max(1, min(8, len(os.sched_getaffinity(0)) // 4)))
    parser.add_argument("--suites", default="python,node,bun", help="comma-separated suites")
    parser.add_argument("--large", action="store_true", help="include tests with large guests")
    parser.add_argument("--host", type=Path, help="controller to test instead of build/bloodbox")
    parser.add_argument("--work", type=Path, default=Path.home() / ".cache",
                        help="directory on the same reflink file system")
    args = parser.parse_args()
    suites = [s for s in args.suites.split(",") if s in ("python", "node", "bun")]
    missing = [s for s in suites if s != "python" and not shutil.which(s)]
    for suite in missing:
        print(f"skip {suite}: not installed")
    LOGS.mkdir(mode=0o700, exist_ok=True)
    try:
        times = json.loads(TIMES.read_text())
    except (OSError, ValueError):
        times = {}
    work = groups(args.patterns, [s for s in suites if s not in missing], times)
    if not work or args.jobs < 1:
        parser.error("no matching tests")
    # Start the longest groups first. New groups count as long.
    work.sort(key=lambda g: -times.get(g[0], 1e9))
    jobs = min(args.jobs, len(work))
    failed, total, omitted = [], 0, 0
    began = time.monotonic()
    env = dict(os.environ, PYTHONPATH="tests", PYTHONDONTWRITEBYTECODE="1")
    if args.large:
        env["BLOODBOX_TEST_LARGE"] = "1"
    with tempfile.TemporaryDirectory(prefix="bloodbox-tests-", dir=args.work) as tmp:
        trees = queue.SimpleQueue()

        def prepare(i):
            where = Path(tmp) / str(i)
            checkout(where, args.host)
            trees.put(where)

        def run(group):
            name, command = group
            where = trees.get()
            start = time.monotonic()
            try:
                r = subprocess.run(command, cwd=where, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            finally:
                trees.put(where)
            text = r.stdout.decode(errors="replace")
            (LOGS / (re.sub(r"[^\w.-]", "_", name) + ".log")).write_text(text)
            return name, r.returncode, time.monotonic() - start, text

        with ThreadPoolExecutor(jobs) as pool:
            list(pool.map(prepare, range(jobs)))
            print(f"{len(work)} groups on {jobs} workers", flush=True)
            for name, code, seconds, text in pool.map(run, work):
                ran, skipped = counts(text)
                total += ran
                omitted += skipped
                times[name] = round(seconds, 2)
                if code:
                    failed.append(name)
                    print(f"FAIL {name} ({seconds:.1f} s)\n" + "\n".join(text.splitlines()[-40:]), flush=True)
    TIMES.write_text(json.dumps(times, indent=1, sort_keys=True))
    print(f"{total} tests, {omitted} skipped, {len(failed)} failed groups, {time.monotonic() - began:.0f} s")
    for name in failed:
        print("  " + name)
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
