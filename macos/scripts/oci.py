#!/usr/bin/env python3
"""Pinned public container images as bloodbox root filesystems, without a container engine.

  oci.py fetch NAME...          download into .cache/dl/oci and verify every SHA-256 (the only step that uses the network)
  oci.py flatten NAME OUT.tar   merge the layers into one tar archive for build-image.sh
  oci.py archive NAME OUT.tar   the unchanged image as an OCI archive, for tools that load one
  oci.py add TAR FILE PATH MODE append a file of ours to a merged archive, owned by root

Images are named in scripts/oci-images.txt by the digest of their arm64 manifest. That digest covers the configuration and all layers, so
a moved tag or a changed registry cannot alter the content. Nothing from an image runs on the host: the merged archive is unpacked in the
builder VM. Downloads are anonymous."""
import hashlib, io, json, pathlib, subprocess, sys, tarfile, tempfile, zlib

TOP = pathlib.Path(__file__).resolve().parent.parent
BLOBS = TOP / ".cache/dl/oci"
MANIFESTS = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
MAX_JSON, MAX_LAYER, MAX_TREE = 4 << 20, 2 << 30, 8 << 30


class Bad(Exception):
    pass


def pins():
    lines = (line.split() for line in (TOP / "scripts/oci-images.txt").read_text().splitlines())
    return {f[0]: (f[1], f[2]) for f in lines if f and not f[0].startswith("#")}


def hexof(digest):
    algorithm, _, value = str(digest).partition(":")
    if algorithm != "sha256" or len(value) != 64 or set(value) - set("0123456789abcdef"): raise Bad(f"unsupported digest {digest!r}")
    return value


def digest_of(path):
    with open(path, "rb") as f: return "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()


# ---- download ----
def curl(*args, stdin=None):
    r = subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--retry", "3", "--connect-timeout", "20", *args], input=stdin, stdout=subprocess.PIPE)
    if r.returncode: raise Bad(f"download failed: {args[-1]}")
    return r.stdout


def blob(repository, digest, kind, limit, auth):
    path = BLOBS / hexof(digest)
    if not path.exists():
        BLOBS.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        header = "Authorization: Bearer " + auth() + "\nAccept: " + ", ".join(MANIFESTS)  # curl drops it when redirected to another host
        curl("-H", "@-", "--max-filesize", str(limit), "-o", str(part), f"https://registry-1.docker.io/v2/{repository}/{kind}/{digest}", stdin=header.encode())
        part.rename(path)
    if path.stat().st_size > limit or digest_of(path) != digest:
        path.unlink(); raise Bad(f"checksum mismatch, removed: {digest}")
    return path


def image(name, auth=None):
    """Manifest, configuration and layer files of a pinned image, all verified. Without auth nothing is downloaded."""
    if name not in pins(): raise Bad(f"{name} is not in scripts/oci-images.txt")
    repository, digest = pins()[name]
    def get(d, kind, limit):
        if auth is None and not (BLOBS / hexof(d)).exists(): raise Bad(f"{name} has not been fetched")
        return blob(repository, d, kind, limit, auth)
    manifest = json.loads(get(digest, "manifests", MAX_JSON).read_bytes())
    if manifest.get("mediaType", MANIFESTS[0]) not in MANIFESTS: raise Bad("not a single-platform manifest")
    config = json.loads(get(manifest["config"]["digest"], "blobs", MAX_JSON).read_bytes())
    if (config.get("os"), config.get("architecture")) != ("linux", "arm64"): raise Bad("not a linux/arm64 image")
    layers = [get(l["digest"], "blobs", MAX_LAYER) for l in manifest["layers"]]
    diff = config["rootfs"]["diff_ids"]
    if len(diff) != len(layers): raise Bad("layers do not match the configuration")
    return manifest, config, layers, diff


def fetch(name):
    repository, token = pins()[name][0], []
    def auth():
        if not token:
            token.append(json.loads(curl(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repository}:pull"))["token"])
        return token[0]
    _, config, layers, _ = image(name, auth)
    print(f"{name}: {repository}, {len(layers)} layers, {sum(p.stat().st_size for p in layers) / 1e6:.0f} MB, verified", file=sys.stderr)


# ---- merge ----
def unzip(source, out, want):
    """Decompress a layer. Its content is checked against the configuration too."""
    h, total, z = hashlib.sha256(), 0, zlib.decompressobj(47)
    with open(source, "rb") as f:
        gz = f.read(2) == b"\x1f\x8b"; f.seek(0)
        while data := f.read(1 << 20):
            while data:
                piece, data = (z.decompress(data, 1 << 22), z.unconsumed_tail) if gz else (data, b"")
                total += len(piece); h.update(piece); out.write(piece)
                if total > MAX_TREE: raise Bad("layer too large")
        if gz and (not z.eof or z.unused_data): raise Bad("damaged gzip layer")
    if "sha256:" + h.hexdigest() != want: raise Bad("layer content does not match the configuration")
    out.seek(0)


def clean(name):
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts or "\0" in name: raise Bad(f"unsafe path in layer: {name!r}")
    return "/".join(parts)


def merge(layers, out):
    """layers: seekable tar files, lowest first. Writes one archive with the files the topmost layer sees."""
    tree, kids, archives = {}, {}, [tarfile.open(fileobj=f, mode="r:") for f in layers]
    parent = lambda p: p.rpartition("/")[0]
    def drop(path):
        for k in list(kids.pop(path, ())): drop(k)
        if tree.pop(path, None): kids.get(parent(path), set()).discard(path)
    for n, archive in enumerate(archives):
        here = {}
        for m in archive:
            path = clean(m.name); base = path.rpartition("/")[2]
            if base == ".wh..wh..opq":
                for k in list(kids.get(parent(path), ())): drop(k)
            elif base.startswith(".wh."): drop(clean(parent(path) + "/" + base[4:]))  # hides what lower layers have, never this layer
            elif path: here[path] = m
        for path, m in here.items():
            up = parent(path)
            while up:  # an entry below a link would land elsewhere
                known = here.get(up) or (tree[up][1] if up in tree else None)
                if known is not None and not known.isdir(): raise Bad(f"{path} is inside something that is not a directory")
                up = parent(up)
            if path in tree and not (m.isdir() and tree[path][1].isdir()): drop(path)
            tree[path] = (n, m); child = path
            while child:
                kids.setdefault(parent(child), set()).add(child); child = parent(child)
    written = set()
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.GNU_FORMAT) as result:
        for n, archive in enumerate(archives):
            for m in archive.getmembers():
                path = clean(m.name)
                if path not in tree or tree[path][1] is not m or m.isdev(): continue  # hidden, or a device: the guest has devtmpfs
                t = tarfile.TarInfo(path); t.mode, t.uid, t.gid, t.mtime, t.type, t.linkname, t.size = m.mode, m.uid, m.gid, int(m.mtime), m.type, m.linkname, m.size
                data = archive.extractfile(m) if m.isreg() else None
                if m.islnk():
                    target = clean(m.linkname)
                    if target in written: t.linkname = target
                    else:  # the other name was replaced or removed by a later layer, this one still has the old content
                        original = archive.getmember(m.linkname)
                        while original.islnk(): original = archive.getmember(original.linkname)
                        t.type, t.linkname, t.size, data = tarfile.REGTYPE, "", original.size, archive.extractfile(original)
                elif not (m.isreg() or m.isdir() or m.issym() or m.isfifo()): raise Bad(f"unsupported entry type: {path}")
                if m.isreg(): t.type = tarfile.REGTYPE
                result.addfile(t, data)
                if not m.isdir(): written.add(path)
    return len(tree)


def flatten(name, target):
    _, _, layers, diff = image(name)
    work = TOP / ".cache/build"; work.mkdir(parents=True, exist_ok=True)
    files = []
    try:
        for path, want in zip(layers, diff):
            files.append(tempfile.TemporaryFile(dir=work)); unzip(path, files[-1], want)
        part = pathlib.Path(str(target) + ".part")
        with open(part, "wb") as out: count = merge(files, out)
        part.rename(target)
    finally:
        for f in files: f.close()
    print(f"{name}: {count} entries, {pathlib.Path(target).stat().st_size / 1e6:.0f} MB", file=sys.stderr)


def archive(name, target):
    manifest, _, layers, _ = image(name)
    digest = pins()[name][1]; body = BLOBS / hexof(digest)
    label = pins()[name][0].removeprefix("library/") + ":latest"
    index = {"schemaVersion": 2, "manifests": [{"mediaType": manifest.get("mediaType", MANIFESTS[0]), "digest": digest, "size": body.stat().st_size,
             "platform": {"os": "linux", "architecture": "arm64"}, "annotations": {"org.opencontainers.image.ref.name": name, "io.containerd.image.name": "docker.io/library/" + label}}]}
    with tarfile.open(target, "w", format=tarfile.GNU_FORMAT) as out:
        for path, text in (("oci-layout", {"imageLayoutVersion": "1.0.0"}), ("index.json", index)):
            data = json.dumps(text).encode(); t = tarfile.TarInfo(path); t.size = len(data); out.addfile(t, io.BytesIO(data))
        for path in dict.fromkeys([body, BLOBS / hexof(manifest["config"]["digest"]), *layers]):
            t = tarfile.TarInfo("blobs/sha256/" + path.name); t.size = path.stat().st_size
            with open(path, "rb") as f: out.addfile(t, f)


def add(target, source, path, mode):
    data = pathlib.Path(source).read_bytes(); t = tarfile.TarInfo(clean(path)); t.size = len(data); t.mode = int(mode, 8)
    with tarfile.open(target, "a", format=tarfile.GNU_FORMAT) as out:
        missing = [d for d in reversed([str(p) for p in pathlib.PurePosixPath(t.name).parents][:-1]) if d not in out.getnames()]
        for d in missing: up = tarfile.TarInfo(d); up.type, up.mode = tarfile.DIRTYPE, 0o755; out.addfile(up)
        out.addfile(t, io.BytesIO(data))


if __name__ == "__main__":
    try:
        what, *rest = sys.argv[1:] or [""]
        if what == "fetch" and rest: [fetch(n) for n in rest]
        elif what in ("flatten", "archive") and len(rest) == 2: {"flatten": flatten, "archive": archive}[what](*rest)
        elif what == "add" and len(rest) == 4: add(*rest)
        else: sys.exit(__doc__)
    except Bad as e: sys.exit(f"oci.py: {e}")
