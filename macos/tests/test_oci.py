#!/usr/bin/env python3
"""The image tool without network or VMs: python3 -I tests/test_oci.py"""
import gzip, hashlib, importlib.util, io, json, pathlib, tarfile, tempfile, unittest

spec = importlib.util.spec_from_file_location("oci", pathlib.Path(__file__).resolve().parent.parent / "scripts/oci.py")
oci = importlib.util.module_from_spec(spec); spec.loader.exec_module(oci)
sha = lambda b: "sha256:" + hashlib.sha256(b).hexdigest()


def layer(*entries):
    """(path, content) for files, (path, None) directories, (path, "->", target) symbolic and (path, "=", target) hard links."""
    f = io.BytesIO()
    with tarfile.open(fileobj=f, mode="w") as t:
        for path, *what in entries:
            m = tarfile.TarInfo(path); m.mode = 0o755; m.uid = 7
            if what[0] is None: m.type = tarfile.DIRTYPE
            elif what[0] == "->": m.type, m.linkname = tarfile.SYMTYPE, what[1]
            elif what[0] == "=": m.type, m.linkname = tarfile.LNKTYPE, what[1]
            elif what[0] == "dev": m.type, m.devmajor, m.devminor = tarfile.CHRTYPE, 1, 3
            else: m.size = len(what[0])
            t.addfile(m, io.BytesIO(what[0]) if isinstance(what[0], bytes) else None)
    f.seek(0); return f


def merged(*layers):
    out = io.BytesIO(); oci.merge(list(layers), out); out.seek(0); result = {}
    with tarfile.open(fileobj=out) as t:
        for m in t:
            if m.islnk(): assert m.linkname in result, "a hard link must follow its target"
            result[m.name] = "dir" if m.isdir() else ("->", m.linkname) if m.issym() else ("=", m.linkname) if m.islnk() else t.extractfile(m).read()
            assert m.uid == 7
    return result


class Merge(unittest.TestCase):
    def test_upper_layers_win(self):
        self.assertEqual(merged(layer(("a", None), ("a/x", b"1"), ("a/y", b"1")), layer(("./a/x", b"2"))), {"a": "dir", "a/y": b"1", "a/x": b"2"})

    def test_whiteouts_hide_only_lower_layers(self):
        low = layer(("a", None), ("a/x", b"1"), ("a/d", None), ("a/d/z", b"1"), ("b", b"1"))
        self.assertEqual(merged(low, layer(("a/.wh.x", b""), ("a/.wh.d", b""), ("a/d", None), ("a/d/new", b"2"))), {"a": "dir", "b": b"1", "a/d": "dir", "a/d/new": b"2"})
        low.seek(0); self.assertEqual(merged(low, layer(("a/new", b"2"), ("a/.wh..wh..opq", b""))), {"a": "dir", "b": b"1", "a/new": b"2"})
        low.seek(0); self.assertEqual(merged(low, layer((".wh.a", b""))), {"b": b"1"})

    def test_type_changes(self):
        self.assertEqual(merged(layer(("a", None), ("a/x", b"1")), layer(("a", b"file"))), {"a": b"file"})
        self.assertEqual(merged(layer(("a", b"file")), layer(("a", None), ("a/x", b"1"))), {"a": "dir", "a/x": b"1"})
        self.assertEqual(merged(layer(("a", b"1")), layer(("a", "->", "/etc/x")))["a"], ("->", "/etc/x"))

    def test_directories_without_an_entry(self):
        self.assertEqual(merged(layer(("a/b/x", b"1")), layer((".wh.a", b""))), {})

    def test_hard_links(self):
        low = layer(("x", b"old"), ("y", "=", "x"), ("z", "=", "y"))
        self.assertEqual(merged(low), {"x": b"old", "y": ("=", "x"), "z": ("=", "y")})
        low.seek(0); self.assertEqual(merged(low, layer(("x", b"new"))), {"y": b"old", "z": ("=", "y"), "x": b"new"})
        low.seek(0); self.assertEqual(merged(low, layer((".wh.x", b""), (".wh.y", b""))), {"z": b"old"})

    def test_unsafe_entries(self):
        for bad in (("../x", b""), ("a/../../x", b"")):
            with self.assertRaises(oci.Bad): merged(layer(bad))
        with self.assertRaises(oci.Bad): merged(layer(("a", "->", "/tmp")), layer(("a/x", b"")))
        with self.assertRaises(oci.Bad): merged(layer(("x", b"1")), layer(("y", "=", "../x")))
        self.assertEqual(merged(layer(("/etc/x", b"1"), ("null", "dev"))), {"etc/x": b"1"})


class Verify(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.addCleanup(self.dir.cleanup)
        self.old = oci.BLOBS, oci.pins; self.addCleanup(lambda: (setattr(oci, "BLOBS", self.old[0]), setattr(oci, "pins", self.old[1])))
        oci.BLOBS = pathlib.Path(self.dir.name)
        raw = layer(("x", b"1")).read(); self.layer = gzip.compress(raw)
        self.make(raw)

    def put(self, data): (oci.BLOBS / sha(data)[7:]).write_bytes(data); return {"digest": sha(data), "size": len(data)}

    def make(self, raw, arch="arm64"):
        config = self.put(json.dumps({"os": "linux", "architecture": arch, "rootfs": {"diff_ids": [sha(raw)]}}).encode())
        digest = self.put(json.dumps({"config": config, "layers": [self.put(self.layer)]}).encode())["digest"]
        oci.pins = lambda: {"t": ("library/t", digest)}

    def test_good_image(self):
        target = pathlib.Path(self.dir.name) / "out.tar"; oci.flatten("t", target)
        with tarfile.open(target) as t: self.assertEqual(t.extractfile("x").read(), b"1")
        oci.archive("t", target)
        with tarfile.open(target) as t: self.assertEqual(len(t.getnames()), 5)

    def test_changed_blob_is_refused_and_removed(self):
        p = oci.BLOBS / sha(self.layer)[7:]; p.write_bytes(self.layer + b"x")
        with self.assertRaisesRegex(oci.Bad, "checksum"): oci.image("t")
        self.assertFalse(p.exists())
        with self.assertRaisesRegex(oci.Bad, "not been fetched"): oci.image("t")

    def test_wrong_content_or_platform(self):
        self.make(b"something else")
        with self.assertRaisesRegex(oci.Bad, "configuration"): oci.flatten("t", pathlib.Path(self.dir.name) / "out.tar")
        self.assertFalse((pathlib.Path(self.dir.name) / "out.tar").exists())
        self.make(b"", "amd64")
        with self.assertRaisesRegex(oci.Bad, "arm64"): oci.image("t")
        for bad in ("sha256:../x", "md5:" + "0" * 32, "sha256:" + "G" * 64):
            with self.assertRaises(oci.Bad): oci.hexof(bad)

    def test_add(self):
        target, mine = (pathlib.Path(self.dir.name) / n for n in ("out.tar", "mine")); oci.flatten("t", target); mine.write_bytes(b"#!/bin/sh\n"); before = target.stat().st_size
        oci.add(target, mine, "opt/new/tool", "755"); oci.add(target, mine, "opt/new/other", "644")
        with tarfile.open(target) as t:
            m = {x.name: x for x in t}; self.assertEqual(len(m), len(t.getnames())); self.assertEqual([(m[n].mode, m[n].uid, m[n].isdir()) for n in ("opt", "opt/new", "opt/new/tool", "opt/new/other")], [(0o755, 0, True)] * 2 + [(0o755, 0, False), (0o644, 0, False)])
            self.assertEqual(t.extractfile("opt/new/tool").read(), mine.read_bytes())
        for bad in ("../x", "a/../../x"):
            with self.assertRaises(oci.Bad): oci.add(target, mine, bad, "644")

    def test_unknown_name(self):
        with self.assertRaises(oci.Bad): oci.image("other")


unittest.main()
