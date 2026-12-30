#!/usr/bin/env python3
"""What the files of snapshots, templates and branches physically contain: python3 -I tests/test_exports.py [TEST...]
The guest writes lines of 64 bytes that name the version they belong to, more than the 32 MiB up to which blocks are copied one by one. The tests then search the files themselves,
not what a VM shows of them: every present version has to be there completely, and no discarded one at all. Free space inside the guest's file system is part of the present state, so versions
that must vanish are overwritten in place or rolled back, not deleted by the guest."""
import array, concurrent.futures as cf, json, os, pathlib, random, shutil, socket, subprocess, sys, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
MIB = 40
RUNS = []


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    def __init__(self, image, *opts, fds=()):
        self.image = image; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5); self.names = []
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()])
        end.close(); self.dog = threading.Timer(50, self.p.kill); self.dog.start()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def save(self): return self.ok("savepoint")["ticket"]
    def write(self, tag, mib=MIB, path="v"):
        """Every line of the file as this version, in the blocks that it already has."""
        self.ok("exec", cmd=f"awk 'BEGIN {{ for (i = 0; i < {mib << 14}; i++) printf \"<{tag}>%058d\\n\", i }}' | dd of={path} bs=1048576 iflag=fullblock conv=notrunc 2>/dev/null; sync", timeout_ms=40000)
    def shows(self, path="v"): return self.ok("exec", cmd=f"head -c 5 {path}")["stdout"]
    def snapshot(self): self.names.append(f"ex-{os.getpid()}-{random.randrange(1 << 40)}"); t = time.time(); self.ok("snapshot", name=self.names[-1]); return self.names[-1], time.time() - t
    def template(self):
        n = self.ok("template")["fd_count"]; _, ctl, _, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(64)); fds = list(array.array("i", b"".join(c[2] for c in ctl))); eq(len(fds), n); return fds
    def __enter__(self): return self
    def __exit__(self, *e):
        for n in self.names: not self.p.poll() and not e[0] and self("delete", name=n); shutil.rmtree(TOP / "build/checkpoints" / self.image / n, ignore_errors=True)
        self.dog.cancel(); self.sock.close()
        if e[0]: self.p.kill()
        self.p.stdin.close(); code = self.p.wait(20); self.p.stdout.close(); assert e[0] or code == 0, code


def files(image, name): d = TOP / "build/checkpoints" / image / name; return {f.name: f for f in d.iterdir() if f.name != "disk.img"}
def count(fd, tags):
    """How often each version occurs in a file, and how much of the drive that file claims."""
    n, at = {t: 0 for t in tags}, 0
    while d := os.pread(fd, 1 << 22, at): # lines never cross a block of 4 KiB, so nothing is cut
        for t in tags: n[t] += d.count(b"<%s>0" % t.encode())
        at += len(d)
    return n, os.fstat(fd).st_blocks * 512
def holds(fds, tags, now, mib=MIB, ram=None, gone=None):
    """The block files contain the present version once and no other. In RAM, versions that were rolled back must not be left either."""
    total, disk = {t: 0 for t in tags}, 0
    for fd in fds: n, b = count(fd, tags); disk += b; total = {t: total[t] + n[t] for t in tags}
    eq(total, {t: mib << 14 if t == now else 0 for t in tags}); assert disk < (mib + 6) << 20, disk
    if ram is not None: n, _ = count(ram, gone); eq(n, {t: 0 for t in gone})
def named(image, name, tags, now, **kw):
    f = files(image, name); fds = [os.open(p, os.O_RDONLY) for n, p in f.items() if n.startswith("blocks")]; ram = os.open(f["ram"], os.O_RDONLY)
    try: assert fds; holds(fds, tags, now, ram=ram, gone=kw.pop("gone", []), **kw); eq(count(os.open(f["state"], os.O_RDONLY), tags)[0], {t: 0 for t in tags})
    finally: [os.close(x) for x in (*fds, ram)]


def test(f):
    for i in ("alpine", "ubuntu") if f.__name__ != "scattered" else ("ubuntu",): RUNS.append((f.__name__, i, lambda i=i: f(i)))


@test
def stack_and_branches(image):
    tags = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    with Box(image) as vm:
        vm.write("AAA"); a = vm.save(); vm.write("BBB"); b = vm.save(); vm.write("CCC"); c = vm.save(); vm.write("DDD")
        n, _ = vm.snapshot(); named(image, n, tags, "DDD") # three older versions are held by the levels
        fds = vm.template()
        try: holds(fds[3:], tags, "DDD"); [eq(count(fd, tags)[0], {t: 0 for t in tags}) for fd in (fds[0], fds[2])]
        except BaseException: [os.close(f) for f in fds]; raise
        vm.ok("release", ticket=c); vm.ok("rollback", ticket=b); eq(vm.shows(), "<BBB>"); n, _ = vm.snapshot(); named(image, n, tags, "BBB", gone=["CCC", "DDD"])
        vm.write("EEE"); vm.ok("release", ticket=a); n, _ = vm.snapshot(); named(image, n, tags, "EEE", gone=["CCC", "DDD"]) # nothing is left of the stack
        with Box(image, fds=fds) as kid: # a branch, which starts from files with holes, and its own exports
            [os.close(f) for f in fds]; eq(kid.shows(), "<DDD>"); k = kid.save(); kid.write("FFF"); n2, _ = kid.snapshot(); named(image, n2, tags, "FFF"); kid.ok("rollback", ticket=k); f2 = kid.template()
            try: holds(f2[3:], tags, "DDD", ram=f2[1], gone=["FFF"])
            finally: [os.close(f) for f in f2]
        with Box(image, "--from", n) as kid: eq(kid.shows(), "<EEE>"); eq(kid.ok("exec", cmd="grep -c '^<EEE>' v")["stdout"], f"{MIB << 14}\n")


@test
def attempts_and_marks(image):
    tags = ["AAA", "BBB", "CCC", "DDD"]
    with Box(image) as vm:
        vm.write("AAA"); vm.ok("mark"); vm.write("BBB"); vm("run_steps", steps=[{"op": "exec", "cmd": "tr A-Z x < v > /tmp/x; dd if=/dev/zero of=v bs=1M count=40 conv=notrunc 2>/dev/null; sync; false"}], timeout_ms=30000); eq(vm.shows(), "<BBB>")
        n, _ = vm.snapshot(); named(image, n, tags, "BBB"); vm.ok("rewind"); n, _ = vm.snapshot(); named(image, n, tags, "AAA", gone=["BBB"]); vm.write("CCC"); vm.ok("unmark"); fds = vm.template()
        try: holds(fds[3:], tags, "CCC")
        finally: [os.close(f) for f in fds]


@test
def scattered(image):
    """Every other block of a large file is replaced: as many pieces as possible. Needs perl, which alpine does not have."""
    tags = ["AAA", "BBB", "CCC"]; mib = 64
    patch = "open(F, '+<', 'v'); for ($i = 0; $i < %d; $i++) { seek(F, $i * 8192, 0); print F sprintf('<%s>%%058d' . chr(10), $i) x 64 } close F; system 'sync'"
    with Box(image) as vm:
        vm.write("AAA", mib); t = vm.save(); vm.ok("exec", argv=["perl", "-e", patch % (mib << 7, "BBB")]); half = {"AAA": mib << 13, "BBB": mib << 13, "CCC": 0}
        def check(name):
            total = {t: 0 for t in tags}
            for f, p in files(image, name).items():
                if f.startswith("blocks"): fd = os.open(p, os.O_RDONLY); n, disk = count(fd, tags); os.close(fd); assert disk < (mib + 6) << 20, disk; total = {t: total[t] + n[t] for t in tags}
            eq(total, half)
        n, s = vm.snapshot(); check(n); assert s < 2, s; vm.ok("exec", argv=["perl", "-e", patch % (mib << 7, "CCC")]); half = {"AAA": mib << 13, "BBB": 0, "CCC": mib << 13}; n, s = vm.snapshot(); check(n); assert s < 2, s
        with Box(image, "--from", n) as kid: eq(kid.ok("exec", cmd="grep -c '^<AAA>' v; grep -c '^<CCC>' v")["stdout"], f"{mib << 13}\n" * 2)
        vm.ok("rollback", ticket=t); eq(vm.ok("exec", cmd="grep -c '^<AAA>' v")["stdout"], f"{mib << 14}\n")


@test
def from_old_files(image):
    """Snapshots of versions before 0.13.0 can have discarded blocks in their files. What is made from them must not."""
    tags = ["AAA", "BBB", "OLD"]
    with Box(image) as vm:
        vm.write("AAA"); t = vm.save(); vm.write("BBB"); n, _ = vm.snapshot(); vm.ok("rollback", ticket=t)
        old = files(image, n)["blocks0"]; line = b"<OLD>" + b"%058d\n" % 0
        with open(old, "r+b") as f: # as if blocks that the map does not lead to had stayed: in the lead, in the holes and at the end
            size = f.seek(0, 2); f.seek(8192); f.write(line * 64); at, holes = 1 << 20, 0
            while at < size:
                f.seek(at); d = f.read(4096)
                if not any(d): f.seek(at); f.write(line * 64); holes += 1
                at += 4096
            f.seek(size + 40960); f.write(line * 6400)
        fd = os.open(old, os.O_RDONLY); eq(count(fd, ["OLD"])[0]["OLD"], (holes + 1) * 64 + 6400); os.close(fd)
        with Box(image, "--from", n) as kid:
            eq(kid.shows(), "<BBB>"); m, _ = kid.snapshot(); named(image, m, tags, "BBB"); fds = kid.template()
            try: holds(fds[3:], tags, "BBB")
            finally: [os.close(f) for f in fds]
        vm.ok("restore", name=n); eq(vm.shows(), "<BBB>"); m, _ = vm.snapshot(); named(image, m, tags, "BBB")


@test
def several_files(image):
    """Each large snapshot leaves the VM with one more file. In the end they are merged."""
    tags = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG"]
    with Box(image) as vm:
        for i, t in enumerate(tags): # one part each, the older parts stay: no file is ever superfluous
            vm.write(t, 33 if not i else 8, f"p{i}"); vm.ok("mark", name=f"m{i}"); vm.write("XXX", 8, "scratch"); vm.ok("rewind", name=f"m{i}"); n, _ = vm.snapshot(); total = {}
            for f, p in files(image, n).items():
                if f.startswith("blocks"): fd = os.open(p, os.O_RDONLY); c, _ = count(fd, tags + ["XXX"]); os.close(fd); total = {k: total.get(k, 0) + v for k, v in c.items()}
            eq(total, {**{k: (33 if not j else 8) << 14 if j <= i else 0 for j, k in enumerate(tags)}, "XXX": 0})
        with Box(image, "--from", n) as kid: eq(kid.ok("exec", cmd="cat p? | wc -c")["stdout"].strip(), str(81 << 20))


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1800:], time.time() - t
    with cf.ThreadPoolExecutor(4) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests on alpine, ubuntu, {bad} failed"); sys.exit(bool(bad))


main()
