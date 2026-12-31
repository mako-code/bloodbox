"""Offline Git patch export. Guest paths are opaque data on the host."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import difflib
import hashlib
import zlib


@dataclass(frozen=True)
class Version:
    kind: str
    mode: int
    data: bytes

    @property
    def git_mode(self):
        """The file mode in Git's notation."""
        if self.kind == "symlink":
            return "120000"
        return "100755" if self.mode & 0o100 else "100644"


@dataclass(frozen=True)
class FileChange:
    path: str
    original: Version | None
    current: Version | None

    @property
    def action(self):
        """What happened to the path, such as added or modified."""
        if self.original is None:
            return "added"
        if self.current is None:
            return "deleted"
        return "modified" if self.original.kind == self.current.kind else "replaced"

    def reverse(self):
        """Return the change that undoes this one."""
        return FileChange(self.path, self.current, self.original)


@dataclass(frozen=True)
class ChangeSet:
    """Immutable file and link contents, independent of any VM or host checkout."""
    files: tuple[FileChange, ...]

    def reverse(self):
        """Return the change set that undoes this one."""
        return ChangeSet(tuple(change.reverse() for change in self.files))

    def diff(self, *, context=3, object_format="sha1"):
        """Generate an unapplied patch for review, including executable modes and binary literals.

        Like Git, the patch tracks files and links. Empty directories, hard-link
        relationships, owners, timestamps and non-executable mode bits are omitted.
        """
        if type(context) is not int or not 1 <= context <= 100:
            raise ValueError("use 1-100 lines of diff context")
        if object_format not in ("sha1", "sha256"):
            raise ValueError("use the repository's sha1 or sha256 object format")
        removed, edited, added = [], [], []
        for f in self.files:
            _valid(f.path)
            if f.action == "replaced":
                removed.append(FileChange(f.path, f.original, None))
                added.append(FileChange(f.path, None, f.current))
            elif f.action == "added":
                added.append(f)
            elif f.action == "deleted":
                removed.append(f)
            else:
                edited.append(f)
        return "".join(_patch(f, context, object_format) for f in removed + edited + added)


def _valid(path):
    if (not path or "\0" in path or
            any(p.lower() in ("", ".", "..", ".git") for p in path.split("/"))):
        raise ValueError(f"unrepresentable Git patch path {path!r}")


def _quoted(path):
    # Quote by byte so tabs, line feeds and multibyte names cannot turn
    # into patch syntax. Git decodes three-digit octal escapes in paths.
    raw = path.encode("utf-8")
    if all(33 <= b < 127 and b not in (34, 92) for b in raw):
        return path
    return '"' + "".join(chr(b) if 33 <= b < 127 and b not in (34, 92)
                         else "\\%03o" % b for b in raw) + '"'


def _identifier(version, algorithm):
    h = hashlib.new(algorithm, usedforsecurity=False)
    if version is None:
        return "0" * (2*h.digest_size)
    h.update(f"blob {len(version.data)}\0".encode("ascii"))
    h.update(version.data)
    return h.hexdigest()


def _literal(body):
    yield f"literal {len(body)}\n"
    packed = zlib.compress(body)
    for i in range(0, len(packed), 52):
        line = packed[i:i+52]
        prefix = chr(len(line) + (64 if len(line) <= 26 else 70))
        yield prefix + base64.b85encode(line, pad=True).decode("ascii") + "\n"
    yield "\n"


def _lines(text):
    # Only LF is a line separator in patches. Preserve CRs and final partial lines.
    parts = text.split("\n")
    return [s+"\n" for s in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _patch(f, context, algorithm):
    old, new = f.original, f.current
    a, b = _quoted("a/"+f.path), _quoted("b/"+f.path)
    before, after = old.data if old else b"", new.data if new else b""
    if old and new and before == after and old.git_mode == new.git_mode:
        return ""
    parts = [f"diff --git {a} {b}\n"]
    if not old:
        parts.append(f"new file mode {new.git_mode}\n")
    elif not new:
        parts.append(f"deleted file mode {old.git_mode}\n")
    elif old.git_mode != new.git_mode:
        parts.append(f"old mode {old.git_mode}\nnew mode {new.git_mode}\n")
    if before == after:
        return "".join(parts)
    mode = " "+old.git_mode if old and new and old.git_mode == new.git_mode else ""
    parts.append(f"index {_identifier(old, algorithm)}..{_identifier(new, algorithm)}{mode}\n")
    # Keep pathological line sets out of SequenceMatcher. A literal patch
    # also preserves bytes that are not UTF-8, including embedded NULs.
    binary = (b"\0" in before or b"\0" in after or
              (before.count(b"\n")+1)*(after.count(b"\n")+1) > 16_000_000 or
              max(before.count(b"\n"),after.count(b"\n")) > 100_000)
    if not binary:
        try:
            left, right = before.decode(), after.decode()
        except UnicodeDecodeError:
            binary = True
    if binary:
        parts.append("GIT binary patch\n")
        parts.extend(_literal(after))
        parts.extend(_literal(before))
    else:
        for line in difflib.unified_diff(_lines(left), _lines(right),
                                         a if old else "/dev/null", b if new else "/dev/null",
                                         n=context):
            parts.append(line)
            if not line.endswith("\n"):
                parts.append("\n\\ No newline at end of file\n")
    return "".join(parts)


def _entries(vm, glob, exclude, max_files):
    entries = {}
    offset = 0
    while True:
        page = vm.changes(glob, exclude=exclude, depth=64, offset=offset,
                          max_results=512, limit=262144, timeout_ms=30000)
        if page["skipped"]:
            raise ValueError(f"incomplete change scan, {page['skipped']} skipped paths")
        for entry in page["entries"]:
            path = entry["path"]
            if path in entries:
                raise RuntimeError("workspace changed during scan")
            if len(entries) >= max_files:
                raise ValueError("change set exceeds max_files")
            entries[path] = entry
        if not page["truncated"]:
            return entries
        if page.get("next_offset", 0) <= offset:
            raise ValueError("incomplete change scan, stopped at "+page.get("stopped","limit"))
        offset = page["next_offset"]


def _version(vm, path, kind, mode, old, budget):
    if not kind or kind == "directory":
        return None
    if kind == "symlink":
        data = vm.readlink(path, original=old, binary=True)
        if len(data) > budget:
            raise ValueError("change set exceeds max_bytes")
        return Version(kind, mode, data)
    if kind != "file":
        raise ValueError(f"cannot export special file {path!r}")
    buf = bytearray()
    while True:
        limit = min(262144, budget-len(buf)+1)
        result = vm.checked("original" if old else "read", path=path, base64=True,
                            offset=len(buf), limit=limit)
        data = base64.b64decode(result["stdout"], validate=True)
        if len(data) > limit or len(buf)+len(data) > budget:
            raise ValueError("change set exceeds max_bytes")
        buf.extend(data)
        if not result["stdout_truncated"]:
            return Version(kind, mode, bytes(buf))
        if not data:
            raise RuntimeError("incomplete file transfer")


def capture(vm, *, glob, exclude, max_bytes, max_files):
    if type(max_bytes) is not int or not 1 <= max_bytes <= 256 << 20:
        raise ValueError("use 1 byte to 256 MiB of file contents")
    if type(max_files) is not int or not 1 <= max_files <= 100000:
        raise ValueError("use 1-100000 changed entries")
    remaining = max_bytes
    entries = _entries(vm, glob, exclude, max_files)
    files = []
    for path, e in sorted(entries.items()):
        before = _version(vm, path, e.get("original_kind"), e.get("original_mode"), True, remaining)
        if before:
            remaining -= len(before.data)
        after = None
        if e["change"] != "deleted":
            after = _version(vm, path, e["kind"], e["mode"], False, remaining)
            if after:
                remaining -= len(after.data)
                if len(after.data) != e["size"]:
                    raise RuntimeError("workspace changed during capture")
        if before or after:
            files.append(FileChange(path, before, after))
    if entries != _entries(vm, glob, exclude, max_files):
        raise RuntimeError("workspace changed during capture")
    return ChangeSet(tuple(files))
