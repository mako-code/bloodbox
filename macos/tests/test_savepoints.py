#!/usr/bin/env python3
"""Nested savepoints against real VMs: python3 -I tests/test_savepoints.py [TEST...]
On Alpine and Ubuntu, booted with one and with four virtual CPUs and started from the prepared snapshot."""
import array, concurrent.futures as cf, json, os, pathlib, random, signal, socket, subprocess, sys, tempfile, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
STARTS = {"1": ("--cpus", "1"), "4": ("--cpus", "4"), "snapshot": ("--snapshot",)}
RUNS = []
PERL = """use Socket; socket(S, PF_INET, SOCK_STREAM, 0); setsockopt(S, SOL_SOCKET, SO_REUSEADDR, 1); bind(S, sockaddr_in($ARGV[0], INADDR_LOOPBACK)) or die; listen(S, 64); $SIG{CHLD} = 'IGNORE';
while (1) { accept(C, S) or next; if (!fork) { $SIG{CHLD} = 'DEFAULT'; open(STDIN, '<&C'); open(STDOUT, '>&C'); close(S); close(C); exec('/bin/sh', '-c', $ARGV[1]) } close(C) }"""


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    def __init__(self, image, *opts, fds=(), checkpoints=True):
        self.image = image; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        env = {**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())} if checkpoints else None
        self.p = subprocess.Popen([BB, "serve", *(["--checkpoints"] if checkpoints else []), *opts, image], stdin=-1, stdout=-1, env=env, pass_fds=[*fds, end.fileno()])
        end.close(); self.dog = threading.Timer(50, self.p.kill); self.dog.start()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def no(self, op, errno=None, **kw): r = self(op, **kw); assert not r["ok"] and "error" in r and "ticket" not in r and r.get("errno") == errno, (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0): r = self.ok("exec", cmd=cmd); eq((r["code"], cmd), (code, cmd)); return r["stdout"]
    def put(self, text, path="f"): self.ok("write", path=path, content=text)
    def get(self, path="f"): return self.ok("read", path=path)["content"]
    def depth(self): d = self.ok("info")["savepoint_depth"]; eq(type(d), int); return d
    def save(self, depth): r = self.ok("savepoint"); eq((set(r), r["savepoint_depth"], type(r["ticket"])), ({"ok", "ticket", "savepoint_depth"}, depth, int)); assert 0 < r["ticket"] < 1 << 31; return r["ticket"]
    def back(self, ticket, depth): r = self.ok("rollback", ticket=ticket); eq((set(r), r["ticket"], r["savepoint_depth"]), ({"ok", "ticket", "savepoint_depth", "rewind_us"}, ticket, depth)); assert type(r["rewind_us"]) is int and r["rewind_us"] >= 0
    def keep(self, ticket, depth): eq(self.ok("release", ticket=ticket), {"ok": True, "ticket": ticket, "savepoint_depth": depth})
    def template(self):
        n = self.ok("template")["fd_count"]; _, ctl, _, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(64)); fds = list(array.array("i", b"".join(c[2] for c in ctl))); eq(len(fds), n); return fds
    def __enter__(self): return self
    def __exit__(self, *e):
        self.dog.cancel(); self.sock.close()
        if e[0]: self.p.kill()
        self.p.stdin.close(); code = self.p.wait(20); self.p.stdout.close(); assert e[0] or code == 0, code


def test(f):
    for i in ("alpine", "ubuntu"):
        for s in STARTS: RUNS.append((f.__name__, f"{i}/{s}", lambda i=i, s=s: f(i, STARTS[s])))
def alone(f): RUNS.append((f.__name__, "", f))


class World:
    """One of everything that a VM can hold. Every use changes all of it, and says what it was."""
    def __init__(self, vm):
        self.vm = vm; vm.put("0"); vm.sh("echo 0 > /tmp/r"); vm.ok("shell", source="n=0; (while :; do sleep 9; done) &"); vm.ok("process_start", process=1, cmd="n=0; while read -r x; do echo $n; n=$x; done")
        vm.ok("process_start", process=2, argv=["nc", "-lk", "-p", "7001", "-e", "cat"] if vm.image == "alpine" else ["perl", "-e", PERL, "7001", "cat"]); vm.ok("wait_port", port=7001); vm.ok("connect", connection=1, port=7001); self.wire("0")
    def wire(self, s):
        vm, out = self.vm, ""
        if s is None:
            while not out.endswith("\n"): out += vm.ok("stream", connection=1, wait_ms=5000)["stdout"]
            return out.strip()
        eq(vm.ok("stream", connection=1, stdin=s + "\n", receive=False)["input_bytes"], len(s) + 1) # stays in the socket of the guest until it is read
    def swap(self, new):
        vm, new = self.vm, str(new); was = [vm.get(), vm.sh("cat /tmp/r").strip(), vm.ok("shell", source=f"echo $n; n={new}")["stdout"].strip(), self.wire(None)]
        vm.put(new); vm.sh(f"echo {new} > /tmp/r"); self.wire(new); out = vm.ok("process_io", process=1, stdin=new + "\n", wait_ms=0)["stdout"]
        while not out.endswith("\n"): out += vm.ok("process_io", process=1, wait_ms=5000)["stdout"]
        eq(len(set(was + [out.strip()])), 1); eq(vm.ok("shell", source="kill -0 $! && echo alive")["stdout"], "alive\n"); return int(was[0])


@test
def all_state(image, start):
    with Box(image, *start) as vm:
        w = World(vm); eq(vm.depth(), 0); a = vm.save(1); eq(w.swap(1), 0); b = vm.save(2); eq(w.swap(2), 1); eq(w.swap(3), 2); c = vm.save(3); eq(w.swap(4), 3)
        eq(vm.depth(), 3); vm.back(c, 2); eq(w.swap(5), 3); d = vm.save(3); eq(w.swap(6), 5); vm.keep(d, 2); eq(w.swap(7), 6)
        vm.ok("exec", cmd="kill -9 -1; sleep .1"); vm.back(b, 1); eq(w.swap(8), 1); eq(vm.depth(), 1) # what a released level had changed is gone too, and what had ended is back
        vm.back(a, 0); eq(w.swap(9), 0); eq(vm.depth(), 0)


@test
def the_terminal(image, start):
    def until(vm, end, out="", **kw): # out: what an earlier reply has brought already
        while not out.endswith(end): r = vm.ok("term_io", wait_ms=2000, **kw); kw = {}; out += r["stdout"]; assert r["running"], out
        return out
    with Box(image, *start) as vm:
        before = vm.save(1); first = vm.ok("term_open", cmd="stty -echo; n=0; printf 'at 0>'; while read -r x; do sleep .03; printf 'was %s>' $n; n=$x; done", wait_ms=0)["stdout"]; until(vm, ">", first); state = lambda: vm.ok("info")["state"]
        a = vm.save(2); eq(until(vm, ">", stdin="1\n"), "was 0>"); b = vm.save(3); early = vm.ok("term_io", stdin="2\n", wait_ms=0)["stdout"]; time.sleep(.1); c = vm.save(4) # with output that nobody has read
        eq(until(vm, ">", early), "was 1>"); vm.no("exec", 16, cmd="true"); vm.back(c, 3); eq(until(vm, ">", early), "was 1>"); eq(until(vm, ">", stdin="3\n"), "was 2>")
        vm.back(b, 2); eq(until(vm, ">", stdin="4\n"), "was 1>"); vm.ok("term_close"); eq(state(), "ready"); vm.sh("true"); vm.back(a, 1); eq(state(), "terminal"); eq(until(vm, ">", stdin="5\n"), "was 0>")
        vm.back(before, 0); eq(state(), "ready"); vm.no("term_io", 25); vm.sh("true")
        a = vm.save(1); vm.ok("term_open", argv=["cat"], wait_ms=0); vm.keep(a, 0); eq(state(), "terminal")


@test
def order_and_bounds(image, start):
    with Box(image, *start) as vm:
        for op in ("rollback", "release"): vm.no(op, ticket=1)
        t = []
        for n in range(16): vm.put(str(n)); t.append(vm.save(n + 1))
        eq(len(set(t)), 16); vm.put("top"); used = vm.ok("info")["disk_blocks_bytes"]; vm.no("savepoint"); eq((vm.depth(), vm.get(), vm.ok("info")["disk_blocks_bytes"]), (16, "top", used))
        for op in ("rollback", "release"):
            for bad in ({}, *({"ticket": x} for x in (t[0], t[14], t[15] + 1, 0, -1, 1 << 31, 1 << 62, True, None, str(t[15]), [str(t[15])], {})), {"ticket": t[15], "name": "x"}, {"ticket": t[15], "force": True}): vm.no(op, **bad)
            for raw in (f"{t[15]}.0", f"{t[15]}e0", "99999999999999999999"): vm.p.stdin.write(f'{{"op":"{op}","ticket":{raw}}}\n'.encode()); vm.p.stdin.flush(); eq(json.loads(vm.p.stdout.readline())["ok"], False)
        vm.no("savepoint", name="x"); vm.no("savepoint", ticket=5); eq((vm.depth(), vm.get()), (16, "top"))
        for n in reversed(range(16)): vm.back(t[n], n); eq(vm.get(), str(n)); vm.no("rollback", ticket=t[n]); vm.no("release", ticket=t[n])
        a = vm.save(1); assert a > max(t); vm.keep(a, 0); vm.no("release", ticket=a)


@test
def above_a_mark(image, start):
    with Box(image, *start) as vm:
        vm.put("base"); vm.ok("mark"); vm.ok("mark", name="other"); vm.put("marked"); a = vm.save(1); vm.put("level"); name = f"sv-{os.getpid()}-{random.randrange(1 << 40)}"; vm.ok("snapshot", name=name)
        try:
            def held():
                for op, kw in (("mark", {}), ("mark", {"name": "new"}), ("rewind", {}), ("rewind", {"name": "other"}), ("unmark", {}), ("unmark", {"name": "other"}), ("restore", {"name": name}), ("restore", {"name": "none"})): vm.no(op, 16, **kw)
                for x in ({"cmd": "true", "language": "exec"}, {"source": "true", "language": "shell"}): vm.no("trial", to_mark=True, **x)
            held(); b = vm.save(2); held(); eq((vm.get(), vm.depth()), ("level", 2)); vm.back(b, 1); vm.back(a, 0); eq(vm.get(), "marked")
            vm.ok("rewind"); eq(vm.get(), "base"); vm.put("x"); vm.ok("trial", language="exec", cmd="true", to_mark=True); eq(vm.get(), "base"); vm.ok("rewind", name="other"); vm.ok("unmark"); vm.ok("mark"); vm.ok("unmark"); vm.ok("unmark", name="other")
            vm.ok("restore", name=name); eq((vm.get(), vm.depth()), ("level", 0)); vm.no("rollback", ticket=a); vm.put("y"); c = vm.save(1); assert c > b; vm.put("z"); vm.back(c, 0); eq(vm.get(), "y"); vm.ok("rewind"); eq(vm.get(), "level")
        finally: vm.ok("delete", name=name)


@test
def tools_inside(image, start):
    with Box(image, *start) as vm:
        vm.ok("shell", source="n=1"); t, had = [], ""
        for depth in range(17):
            if depth: t.append(vm.save(depth))
            if depth not in (0, 1, 7, 16): continue
            bad = [{"op": "write", "path": "f", "data": "bad"}, {"op": "shell", "source": "n=2"}, {"op": "exec", "cmd": "exit 3"}]
            r = vm("run_steps", steps=bad); eq((r["ok"], r["code"], r["rolled_back"]), (False, 3, True)); r = vm.ok("run_steps", steps=bad[:2], dry_run=True); eq(r["rolled_back"], True)
            r = vm("exec_many", commands=[{"cmd": "echo bad > f"}, {"cmd": "false"}]); eq((r["code"], r["rolled_back"]), (1, True)); r = vm("run_steps", steps=[{"op": "exec", "cmd": "echo x > f; sleep 9"}], timeout_ms=50); eq((r["timed_out"], r["rolled_back"]), (True, True))
            eq(vm.ok("trial", language="shell", source="n=3; echo $n")["stdout"], "3\n"); eq(vm.ok("trial", language="exec", cmd="cat f 2>/dev/null; echo bad > f; kill -9 -1")["stdout"], had); eq(vm.ok("trial", language="exec", cmd="sleep 9", timeout_ms=30)["timed_out"], True)
            eq(vm.sh("cat f 2>/dev/null; true"), had); eq(vm.ok("shell", source="echo $n")["stdout"], f"{depth + 1 if depth else 1}\n" if not had else f"{len(had)}\n"); eq(vm.depth(), depth)
            had += "k"; r = vm.ok("run_steps", steps=[{"op": "write", "path": "f", "data": had}, {"op": "shell", "source": f"n={len(had)}"}]); eq(r["rolled_back"], False); eq((vm.get(), vm.depth()), (had, depth))
        for n, want in ((16, "kkk"), (15, "kkk"), (7, "kk"), (1, "k")):
            while len(t) >= n: vm.back(t.pop(), len(t)) if len(t) == n else vm.keep(t.pop(), len(t))
            eq(vm.get(), want)
        eq(vm.ok("shell", source="echo $n")["stdout"], "1\n")


@test
def published_from_inside(image, start):
    with Box(image, *start) as vm:
        w = World(vm); a = vm.save(1); eq(w.swap(1), 0); b = vm.save(2); eq(w.swap(2), 1); fds = vm.template(); name = f"sv-{os.getpid()}-{random.randrange(1 << 40)}"; vm.ok("snapshot", name=name); eq(w.swap(3), 2)
        try:
            for opts in ({"fds": fds}, {"opts": ("--from", name)}):
                with Box(image, *opts.get("opts", ()), fds=opts.get("fds", ())) as kid:
                    k = World.__new__(World); k.vm = kid; eq(kid.depth(), 0)
                    for x in (a, b): kid.no("rollback", ticket=x); kid.no("release", ticket=x)
                    c = kid.save(1); eq(k.swap(9), 2); kid.back(c, 0); eq(k.swap(8), 2); kid.ok("rewind"); eq(k.swap(7), 2); c = kid.save(1); kid.no("rewind", 16); kid.keep(c, 0)
        finally: [os.close(f) for f in fds]; vm.ok("delete", name=name)
        eq(vm.depth(), 2); eq(w.swap(4), 3); vm.back(b, 1); eq(w.swap(5), 1); vm.back(a, 0); eq(w.swap(6), 0)


@test
def many_blocks(image, start):
    with Box(image, *start) as vm: # beyond 32 MiB a snapshot clones the files with the blocks instead of copying
        big = lambda k: vm.sh(f"awk 'BEGIN {{ for (i = 0; i < 196608; i++) printf \"{k}%062d\\n\", i }}' > big; sync; md5sum < big"); have = lambda: vm.sh("echo 3 > /proc/sys/vm/drop_caches 2>/dev/null; md5sum < big"); names = []
        sums, t = [big("a")], []
        for n in range(1, 5):
            t.append(vm.save(n)); sums.append(big("abcde"[n]))
            if n > 2: names.append(f"sv-{os.getpid()}-{random.randrange(1 << 40)}"); vm.ok("snapshot", name=names[-1]); eq(have(), sums[-1])
        try:
            with Box(image, "--from", names[0]) as kid: eq((kid.sh("md5sum < big"), kid.depth()), (sums[3], 0))
            full = vm.ok("info")["disk_blocks_bytes"]; assert full >= 5 * 12 << 20, full; vm.keep(t[3], 3); eq(have(), sums[4]); assert vm.ok("info")["disk_blocks_bytes"] <= full + (1 << 20)
            for n in (2, 1, 0): vm.back(t[n], n); eq(have(), sums[n])
            assert vm.ok("info")["disk_blocks_bytes"] < 20 << 20 # what the levels had held is free again
            vm.ok("restore", name=names[1]); eq(have(), sums[4])
        finally: [vm.ok("delete", name=n) for n in names]


@test
def what_levels_take(image, start):
    with Box(image, *start, "--mem", "512") if "--snapshot" not in start else Box(image, *start) as vm:
        size = lambda: (lambda r: (r["savepoint_memory_bytes"], r["savepoint_disk_bytes"]))(vm.ok("info")); eq(vm.ok("info")["savepoint_memory_bytes"], 0); assert "savepoint_disk_bytes" in vm.ok("info")
        def fill(way): t = []; [(t.append(vm.save(n + 1)), vm.sh(way.replace("%d", str(n)))) for n in range(16)]; time.sleep(.05); return t
        def empty(t): [vm.back(k, n) for n, k in reversed(list(enumerate(t)))]; eq(size(), (0, 0))
        def big(tag, path): return f"awk 'BEGIN {{ for (i = 0; i < 65536; i++) printf \"{tag}%061d\\n\", i }}' | dd of={path} bs=64k iflag=fullblock conv=notrunc 2>/dev/null; sync" # 4 MiB, without two equal blocks
        for path in ("v", "/tmp/v"): vm.sh(big("xx", path))
        t = fill("true"); a = size(); assert a[0] < 16 << 20 and a[1] < 4 << 20, a; empty(t)
        t = fill(big("xx", "/tmp/v")); same = size()[0]; empty(t) # the same bytes again in every level
        t = fill(big("xx", "v")); b = size(); assert b[1] < 12 << 20, b; empty(t)
        t = fill("n=$(printf %02x %d); " + big("'$n'", "/tmp/v")); b = size()[0]; assert same + (20 << 20) < b, (same, b) # two bytes of each line differ
        for n in reversed(range(16)): vm.back(t[n], n); eq(vm.sh("head -c 2 /tmp/v"), f"{n - 1:02x}" if n else "xx")
        eq(size(), (0, 0)); k = vm.save(1); vm.sh("head -c 100000000 /dev/zero > /tmp/z"); assert size()[0] < 16 << 20, size(); vm.back(k, 0) # pages that were empty before cost nothing
        eq(vm.sh("ls /tmp/z 2>&1; md5sum < /tmp/v"), vm.sh("ls /tmp/z 2>&1; md5sum < v"))


@test
def over_and_over(image, start):
    with Box(image, *start) as vm:
        t = [vm.save(n + 1) for n in range(14)]; fds = lambda: len(subprocess.run(["/usr/sbin/lsof", "-p", str(vm.p.pid)], capture_output=True, text=True).stdout.splitlines()); size = lambda: vm.ok("info")["host_footprint_bytes"]; seen = {t[-1]}
        for phase in range(2):
            for i in range(150):
                a = vm.save(15); vm.put(f"{i}"); b = vm.save(16); vm.put(f"{i} again"); vm.keep(b, 15) if i % 3 else vm.back(b, 15); eq(vm.get(), f"{i} again" if i % 3 else f"{i}"); vm.back(a, 14) if i % 2 else vm.keep(a, 14); assert not {a, b} & seen and a < b; seen |= {a, b}
            if not phase: files, first = fds(), size()
        eq(fds(), files); assert size() - first < 16 << 20, (first, size()); eq(vm.depth(), 14)
        for n in reversed(range(14)): vm.back(t[n], n)
        vm.no("read", 2, path="f")


@alone
def big_and_other_sizes():
    for opts in (("--mem", "4096", "--cpus", "2"), ("--mem", "64"), ("--mem", "600", "--cpus", "8")):
        with Box("alpine", *opts) as vm:
            t = []
            for n in range(16): t.append(vm.save(n + 1)); vm.sh(f"echo {n} > f; dd if=/dev/urandom of=/tmp/x bs=1M count=2 2>/dev/null; md5sum < /tmp/x > sum")
            vm.no("savepoint")
            for n in reversed(range(16)): eq(vm.get(), f"{n}\n"); vm.sh("test \"$(md5sum < /tmp/x)\" = \"$(cat sum)\""); vm.back(t[n], n)
            vm.no("read", 2, path="f")


@alone
def memory_given_back():
    size = lambda vm: (lambda r: (r["host_footprint_bytes"] >> 20, r["savepoint_memory_bytes"] >> 20))(vm.ok("info"))
    def fresh(): # about 2 s after the boot the guest reports what is free, and macOS gets it back. Nothing may bring it into use again
        with Box("alpine", "--mem", "512") as vm:
            vm.sh("echo old > /tmp/f"); t = [vm.save(1), vm.save(2)]; time.sleep(4); vm.sh("echo new > /tmp/f"); t += [vm.save(3)]; vm.sh("true"); t += [vm.save(4)]; time.sleep(.3); a = size(vm); assert a[0] < 80 and a[1] < 10, a
            for n in (3, 2, 1): vm.back(t[n], n)
            eq(vm.sh("cat /tmp/f"), "old\n"); a = size(vm); assert a[0] < 80, a
    def used(): # free pages that had content at the savepoint are kept once
        with Box("alpine", "--mem", "512") as vm:
            vm.sh("head -c 200000000 /dev/zero | tr '\\0' x > /tmp/z; rm /tmp/z; echo old > /tmp/f"); t = [vm.save(1), vm.save(2)]; time.sleep(6); vm.sh("echo new > /tmp/f"); t += [vm.save(3)]; vm.sh("true"); t += [vm.save(4)]; time.sleep(.5); a = size(vm); assert a[0] < 290, a
            vm.back(t[3], 3); vm.back(t[2], 2); vm.sh("head -c 200000000 /dev/zero | tr '\\0' y > /tmp/z"); eq(vm.sh("tr -d y < /tmp/z | wc -c").strip(), "0"); vm.back(t[1], 1); vm.back(t[0], 0); eq((vm.sh("ls /tmp"), size(vm)[1]), ("f\n", 0)); a = size(vm); assert a[0] < 290, a
    with cf.ThreadPoolExecutor(2) as ex: [f.result() for f in (ex.submit(fresh), ex.submit(used))]


@alone
def only_with_checkpoints():
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        for opts in ((), ("--disk", f"{d}/disk")):
            with Box("alpine", *opts, checkpoints=False) as vm:
                vm.put("x"); eq(vm.depth(), 0)
                for op, kw in (("savepoint", {}), ("rollback", {"ticket": 1}), ("release", {"ticket": 1})): vm.no(op, **kw)
                eq(vm.get(), "x")
        p = subprocess.run([BB, "serve", "--checkpoints", "--disk", f"{d}/disk", "alpine"], capture_output=True, stdin=subprocess.DEVNULL); eq(p.returncode, 125)


@alone
def killed_anywhere():
    def one(k):
        rng = random.Random(k)
        with Box("alpine", "--cpus", str(1 + k % 4)) as vm:
            t = [vm.save(n + 1) for n in range(8)]; vm.p.stdin.write(b"".join(json.dumps(r).encode() + b"\n" for n in reversed(range(8)) for r in ({"op": "exec", "cmd": "echo x >> f; sync"}, {"op": "rollback", "ticket": t[n]}))); vm.p.stdin.flush()
            time.sleep(rng.random() * .015); vm.p.send_signal(signal.SIGKILL); eq(vm.p.wait(10), -9); vm.p = subprocess.Popen(["true"], stdin=-1, stdout=-1) # the files are checked at the end
    with cf.ThreadPoolExecutor(4) as ex: list(ex.map(one, range(24)))


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1800:], time.time() - t
    with cf.ThreadPoolExecutor(6) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests on alpine, ubuntu, {bad} failed"); sys.exit(bool(bad))


main()
