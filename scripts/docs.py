#!/usr/bin/env python3
"""Fill in the generated parts of docs/: contents, page navigation, index and API reference.

Run it after changing a heading, a page or a docstring. --check only compares.
"""
import argparse
import importlib
import inspect
import re
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"

PAGES = (
    ("Getting started", (
        ("installation", "build Bloodbox on Linux or macOS"),
        ("quickstart", "start a VM, run commands, fork a running machine"),
    )),
    ("Using a VM", (
        ("vms", "create, size, limit and inspect virtual machines"),
        ("commands", "output, timeouts, groups of commands and live interpreters"),
        ("files", "read, edit, search, export changes and move large files"),
        ("processes", "background jobs, pipes, terminals and servers"),
        ("network", "let a guest reach the hosts you name, and nothing else"),
        ("language-servers", "diagnostics and code navigation inside the VM"),
    )),
    ("Copies and time travel", (
        ("rollback", "trials, attempts, marks and nested savepoints"),
        ("forks", "copy a running VM, score candidates, pools and sessions"),
        ("snapshots", "save a machine to disk and continue later"),
        ("remember", "skip an install or build that already ran"),
    )),
    ("Agents and clients", (
        ("mcp", "give a model its own VM through the Model Context Protocol"),
        ("asyncio", "many VMs in one asynchronous Python program"),
        ("javascript", "Node, Bun and TypeScript"),
        ("protocol", "use Bloodbox from any other language"),
    )),
    ("Images and machines", (
        ("images", "developer images, your own images and your project"),
        ("disks", "data volumes and raw disks"),
        ("docker", "a Docker engine inside a VM"),
        ("clusters", "connect VMs and copy the whole group"),
        ("systems", "boot a complete Linux with systemd"),
        ("cloud", "official Debian and Ubuntu cloud images"),
    )),
    ("In practice", (
        ("cookbook", "complete solutions for common jobs"),
        ("performance", "how to structure work, and what the tuning options do"),
        ("troubleshooting", "error messages and what to do about them"),
    )),
    ("Reference", (
        ("cli", "all commands and options"),
        ("api", "all classes and methods of the Python client"),
    )),
    ("Internals", (
        ("design", "how a VM, its memory and its checkpoints work"),
        ("status", "measurements, test results and limits"),
        ("testing", "run the tests and reproduce the workloads"),
    )),
)

# Class names by section. Async classes only differ in having to be awaited.
API = (
    ("Virtual machines", (("bloodbox", "Box"), ("bloodbox", "System"), ("sdk.serial", "Serial"),
                          ("bloodbox", "ToolError"))),
    ("Undo and copies", (("bloodbox", "Attempt"), ("bloodbox", "Template"), ("sdk.rollouts", "Rollouts"),
                         ("sdk.rollouts", "Outcome"), ("sdk.sessions", "Sessions"), ("sdk.pools", "Pool"),
                         ("sdk.storage", "Snapshot"))),
    ("Processes and connections", (("sdk.jobs", "Job"), ("sdk.processes", "Process"),
                                   ("sdk.processes", "ProcessChunk"), ("sdk.streams", "Connection"),
                                   ("sdk.streams", "Transfer"), ("sdk.jobs", "Response"),
                                   ("sdk.lsp", "LanguageServer"))),
    ("Files and disks", (("sdk.changes", "ChangeSet"), ("sdk.changes", "FileChange"),
                         ("sdk.storage", "Volume"))),
    ("Groups and containers", (("sdk.link", "Link"), ("sdk.cluster", "Cluster"),
                               ("sdk.cluster", "ClusterTemplate"), ("sdk.cluster_store", "ClusterSnapshot"),
                               ("sdk.containers", "Containers"), ("sdk.containers", "Container"))),
)

CONSTRUCTORS = {"Box", "System", "Volume", "Snapshot", "Cluster", "ClusterSnapshot", "Link"}


def anchor(heading, seen):
    """The fragment GitHub gives a heading."""
    text = re.sub(r"\[([^]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").lower()
    slug = re.sub(r"[^\w\- ]", "", text).replace(" ", "-")
    count = seen.get(slug, 0)
    seen[slug] = count + 1
    return f"{slug}-{count}" if count else slug


def headings(source):
    """Yield (level, text, anchor) outside of code blocks."""
    seen, fenced = {}, False
    for line in source.split("\n"):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and (match := re.fullmatch(r"(#{1,6}) (.+)", line)):
            yield len(match[1]), match[2], anchor(match[2], seen)


def fill(source, name, content, page):
    start, end = f"<!-- {name} -->\n", f"<!-- /{name} -->"
    before, found, rest = source.partition(start)
    _, closed, after = rest.partition(end)
    if not found or not closed:
        raise SystemExit(f"docs/{page} lacks the {name} markers")
    return before + start + content + end + after


def contents(source, depth):
    return "".join("  " * (level - 2) + f"- [{text.replace('`', '')}](#{link})\n"
                   for level, text, link in headings(source) if 2 <= level <= depth)


def title(source):
    return next(text for level, text, _ in headings(source) if level == 1)


def signature(function, bound):
    parameters = list(inspect.signature(function).parameters.values())
    if bound:
        parameters = parameters[1:]
    parameters = [p.replace(annotation=p.empty) for p in parameters if not p.name.startswith("_")]
    return str(inspect.Signature(parameters))


def code(name, arguments):
    """One line, or as many as a long signature needs."""
    lines = textwrap.wrap(name + arguments, 96, subsequent_indent="    ", break_long_words=False)
    return "```python\n" + "\n".join(lines) + "\n```\n"


def prose(text):
    """Docstrings are plain text, so keep names and tags from turning into markup."""
    def mark(match):
        return f"`{match[0]}`"
    text = re.sub(r"(?<![\w`\"/.])(?:\w+\.)*\w+\([\w=\", ]*\)|\b\w+=(?:\"[^\"]*\"|\w+)|\b[a-z]+(?:_[a-z0-9]+)+\b|"
                  r"(?<!\w)--[a-z-]+", mark, text)
    return text.replace("<", "&lt;").replace("*", "\\*")


def members(cls):
    for name, value in vars(cls).items():
        if name.startswith("_"):
            continue
        kind, function = "method", value
        if isinstance(value, (classmethod, staticmethod)):
            kind, function = type(value).__name__, value.__func__
        elif isinstance(value, property):
            kind, function = "property", value.fget
        elif not inspect.isfunction(value):
            continue
        yield name, kind, function, inspect.getdoc(function)


def reference():
    out = ["# Python API reference\n\n<!-- toc -->\n<!-- /toc -->\n\n"
           "Every public class and method, generated from the source. The [guides](README.md) explain how to\n"
           "use them together. All names are in the module `bloodbox`, or are returned by its methods.\n\n"
           "`AsyncBox`, `AsyncSystem` and the objects they return have the same methods, which you `await`.\n"
           "See [Python with asyncio](asyncio.md).\n"]
    lacking = []
    for section, classes in API:
        out.append(f"\n## {section}\n")
        for module, name in classes:
            cls = getattr(importlib.import_module(module), name)
            if not cls.__doc__:
                lacking.append(name)
            out.append(f"\n### {name}\n\n{prose(inspect.getdoc(cls) or '')}\n")
            init = vars(cls).get("__init__")
            if name in CONSTRUCTORS and init:
                out.append("\n" + code(name, signature(init, True)))
            names = [method for method, *_ in members(cls)]
            if len(names) > 6:
                out.append("\n" + " · ".join(f"[{n}](#{name.lower()}{n})" for n in names) + "\n")
            for method, kind, function, doc in members(cls):
                if not doc:
                    lacking.append(f"{name}.{method}")
                call = f"{name}.{method}"
                shown = code(name + "." + method if kind in ("classmethod", "staticmethod") else method,
                             "" if kind == "property" else signature(function, kind != "staticmethod"))
                out.append(f"\n#### {call}\n\n{shown}\n{prose(doc or '')}\n")
    if lacking:
        raise SystemExit("docstrings are missing: " + ", ".join(lacking))
    out.append("\n<!-- nav -->\n<!-- /nav -->\n")
    return "".join(out)


def build():
    """Return the wanted text of every page."""
    order = [name for _, pages in PAGES for name, _ in pages]
    unlisted = {p.stem for p in DOCS.glob("*.md")} - {*order, "README"}
    if unlisted:
        raise SystemExit("add to PAGES in scripts/docs.py: " + ", ".join(sorted(unlisted)))
    pages = {name: reference() if name == "api" else (DOCS / f"{name}.md").read_text() for name in order}
    titles = {name: title(source) for name, source in pages.items()}
    result = {}
    for i, (name, source) in enumerate(pages.items()):
        around = []
        if i:
            around.append(f"← [{titles[order[i - 1]]}]({order[i - 1]}.md)")
        around.append("[All pages](README.md)")
        if i + 1 < len(order):
            around.append(f"[{titles[order[i + 1]]}]({order[i + 1]}.md) →")
        source = fill(source, "toc", contents(source, 3), f"{name}.md")
        result[f"{name}.md"] = fill(source, "nav", "\n---\n\n" + " &nbsp;·&nbsp; ".join(around) + "\n\n",
                                    f"{name}.md")
    index = "".join(f"\n### {section}\n\n" +
                    "".join(f"- **[{titles[name]}]({name}.md)**: {text}\n" for name, text in entries)
                    for section, entries in PAGES)
    result["README.md"] = fill((DOCS / "README.md").read_text(), "index", index + "\n", "README.md")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if a page is out of date")
    check = parser.parse_args().check
    sys.path.insert(0, str(ROOT))
    stale = []
    for name, text in build().items():
        path = DOCS / name
        if not path.exists() or path.read_text() != text:
            stale.append(name)
            if not check:
                path.write_text(text)
    if stale:
        print(("out of date, run python3 scripts/docs.py: " if check else "updated ") + ", ".join(stale))
    return 1 if check and stale else 0


if __name__ == "__main__":
    sys.exit(main())
