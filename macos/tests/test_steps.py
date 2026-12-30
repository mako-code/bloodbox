#!/usr/bin/env python3
"""run_steps against real VMs: python3 -I tests/test_steps.py [TEST...]
Tests that take a VM run on Alpine and Ubuntu, with one and with four virtual CPUs, without --checkpoints unless they need it."""
import base64, concurrent.futures as cf, hashlib, itertools, json, os, pathlib, random, subprocess, sys, tempfile, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
VMS = [(image, cpus) for image in ("alpine", "ubuntu") for cpus in (1, 4)]
ALL = bytes(range(256))
RUNS = []
b64 = lambda b: base64.b64encode(b).decode()


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"
def W(path, data): return {"op": "write", "path": path, "data": data} if isinstance(data, str) else {"op": "write", "path": path, "data": b64(data), "base64": True}
def R(path, offset=None): return {"op": "read", "path": path} | ({} if offset is None else {"offset": offset})
def X(cmd, **kw): return {"op": "exec", "cmd": cmd, **kw}


class Box:
    def __init__(self, image, *opts): self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=-1, stdout=-1); self.dog = threading.Timer(40, self.p.kill); self.dog.start()
    def raw(self, line): self.p.stdin.write(line + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): return self.raw(json.dumps({"op": op, **kw}).encode())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0): r = self.ok("exec", cmd=cmd); eq((r["code"], cmd), (code, cmd)); return r["stdout"]
    def ls(self): return self.sh("find . | sort | tail -n +2").split()

    def steps(self, *steps, **kw):
        """Checks what every reply must satisfy, and decodes the output to bytes."""
        kw.setdefault("base64", True); r = self("run_steps", steps=list(steps), **kw)
        if "error" in r: assert "results" not in r and not r["ok"], r; return r
        rows, atomic, limit = r["results"], kw.get("atomic", True), min(kw.get("limit", 16384), 262144 // len(steps) - 40)
        codes = [x["code"] for x in rows]; bad = [c for c in codes if c]
        eq((r["ok"], r["code"]), (not bad and not r["timed_out"], 124 if r["timed_out"] else (bad or [0])[0])); eq([x["ok"] for x in rows], [not c for c in codes])
        eq(r["rolled_back"], atomic and (not r["ok"] or kw.get("dry_run", False))); eq(("rewind_us" in r, "mark_us" in r), (r["rolled_back"], atomic)); eq(r["stream_limit"], limit)
        if len(rows) < len(steps): assert r["timed_out"] or (kw.get("stop_on_error", True) and codes[-1] and not any(codes[:-1])), r
        keys = {"ok", "code", "elapsed_us", "timed_out"} | {a + b for a in ("stdout", "stderr") for b in ("", "_bytes", "_truncated")}
        for s, x in zip(steps, rows):
            assert keys <= set(x) <= keys | {a + b for a in ("stdout", "stderr") for b in ("_total_bytes", "_split")}, x
            for k in ("stdout", "stderr"):
                x[k] = base64.b64decode(x[k], validate=True) if kw["base64"] else x[k].encode(); cut = x[k + "_truncated"]
                if kw["base64"]: eq(len(x[k]), x[k + "_bytes"])
                eq((k + "_total_bytes" in x, k + "_split" in x), (cut, cut and s["op"] == "exec" and kw.get("capture") == "head_tail")); assert not cut or x[k + "_total_bytes"] > x[k + "_bytes"] == limit
            if s["op"] == "write": eq(x["stdout"], b"")
            if s["op"] != "exec": assert bool(x["stderr"]) == bool(x["code"]) and not (x["code"] and x["stdout"]), x
        return r

    def out(self, *steps, **kw): r = self.steps(*steps, **kw); assert r["ok"], r; return [x["stdout"] for x in r["results"]]
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); rc = self.p.wait(20); self.p.stdout.close(); self.dog.cancel()
        if not a[0]: eq((rest, rc), (b"", 0))


def test(*opts, vms=VMS):
    def add(f):
        def one(image, cpus):
            with Box(image, "--cpus", str(cpus), *opts) as vm: f(vm)
        RUNS.extend((f.__name__, f"{image}/{cpus}", lambda image=image, cpus=cpus: one(image, cpus)) for image, cpus in vms); return f
    return add


@test()
def a_repair_in_one_request(vm):
    vm.ok("write", path="calc.sh", content="echo $(($1 - $2))\n")
    check = X('test "$(sh calc.sh 2 3)" = 5 && echo pass || { echo fail >&2; exit 3; }')
    r = vm.steps(R("calc.sh"), check, W("calc.sh", "echo $(($1 + $2))\n"), check, stop_on_error=False)
    eq([(x["code"], x["stdout"], x["stderr"]) for x in r["results"]], [(0, b"echo $(($1 - $2))\n", b""), (3, b"", b"fail\n"), (0, b"", b""), (0, b"pass\n", b"")]); eq(r["code"], 3)
    eq(vm.ok("read", path="calc.sh")["content"], "echo $(($1 - $2))\n") # one step failed, so all is undone
    eq(vm.out(W("calc.sh", "echo $(($1 + $2))\n"), check, R("calc.sh", 5)), [b"", b"pass\n", b"$(($1 + $2))\n"]); vm.sh("sh calc.sh 1 1 | grep -qx 2")


@test()
def steps_see_each_other(vm):
    # Text output, environment, cwd, argv, stdin, parents created on the way, links, and files that are replaced or renamed in between.
    r = vm.steps(W("a/b/c", "one\n"), X("cat b/c; echo two >> b/c", cwd="a"), R("a/b/c"), {"op": "exec", "argv": ["sh", "-c", "cat; printf %s \"$V\""], "stdin": "in ", "env": {"V": "v=w"}}, X("ln -s a/b/c l; mv a/b/c a/b/d; ln -sf d a/b/c"),
                 R("l", 4), W("l", "new"), R("a/b/d"), X("test -L l && test -L a/b/c && stat -c '%a %u %g' a/b/d"), W("empty", ""), R("empty"), R("empty", 9), base64=False)
    eq([x["stdout"] for x in r["results"]], [b"", b"one\n", b"one\ntwo\n", b"in v=w", b"", b"two\n", b"", b"new", b"644 1000 1000\n", b"", b"", b""]); eq(r["ok"], True)
    r = vm.steps(X("printf '#!/bin/sh\\necho old\\n' > run; chmod 750 run; ./run"), W("run", "#!/bin/sh\necho fresh\n"), X("./run; stat -c %a run")); eq([x["stdout"] for x in r["results"]], [b"old\n", b"", b"fresh\n750\n"])
    eq([x["stdout"] for x in vm.steps(W("bad", ALL), R("bad"), base64=False)["results"]][1], ALL.decode("utf-8", "replace").encode()) # like every text reply


@test()
def failures_are_results(vm):
    vm.sh("mkdir d; echo x > secret; chmod 0 secret; mkdir ro; echo r > ro/f; chmod 555 ro; mkfifo pipe; ln -s /etc/passwd out; ln -s loop loop; echo keep > f")
    want = [(R("none"), "no such file or directory"), (R("d"), "is a directory"), (W("d", "x"), "is a directory"), (R("secret"), "permission denied"), (W("ro/new", "x"), "permission denied"), (R("out"), "path escapes the workspace"),
            (W("out", "x"), "path escapes the workspace"), (R("loop"), "too many symbolic links"), (R("pipe"), "not a regular file or invalid argument"), (R("f/x"), "not a directory"), (W("f/x", "x"), "not a directory"), (W("n" * 300, "x"), "file name too long"),
            (R("/".join(["d"] * 2000)), "no such file or directory")]
    for atomic in (True, False):
        r = vm.steps(W("f", "changed"), *(s for s, _ in want), X("exit 7"), {"op": "exec", "argv": ["no-such-program"]}, X("true", cwd="none"), W("g", "x"), stop_on_error=False, atomic=atomic)
        eq([(x["code"], x["stderr"].decode()) for x in r["results"][1:-4]], [(1, f"bloodbox: {s['path']}: {why}\n") for s, why in want]); eq([x["code"] for x in r["results"][-4:]], [7, 127, 126, 0]); eq(r["code"], 1)
        eq((vm.ok("read", path="f")["content"], "./g" in vm.ls()), ("keep\n", False) if atomic else ("changed", True))
        r = vm.steps(W("h", "x"), R("none"), W("i", "x"), atomic=atomic); eq((len(r["results"]), "./h" in vm.ls(), "./i" in vm.ls()), (2, not atomic, False))
    r = vm.steps(R("none"), limit=9, capture="tail"); eq((r["results"][0]["stderr"], r["results"][0]["stderr_total_bytes"]), (b"bloodbox:", len("bloodbox: none: no such file or directory\n")))
    eq(vm.sh("cat /etc/passwd | grep -c changed", 1), "0\n")


@test()
def nothing_runs_unless_all_is_valid(vm):
    bad = [{}, {"op": 1}, {"op": "exec"}, {"op": "exec\0", "cmd": "true"}, {"cmd": "true"}, "exec", 7, None, ["read"], R(""), R("../a"), R("a/../b"), R("a/.."), R("/etc/passwd"), R("a\0b"), R("a" * 4096), R("a", -1), R("a", 1 << 63), R("a", "1"), R("a", True), {**R("a"), "limit": 5},
           {**R("a"), "base64": True}, {**R("a"), "cmd": "echo"}, {**R("a"), "data": "x"}, {"op": "read"}, {"op": "read", "path": 1}, {"op": "write", "path": "a"}, {"op": "write", "data": "a"}, {"op": "write", "path": "a", "data": 1}, {"op": "write", "path": "a", "data": ["a"]},
           {**W("a", "%%%"), "base64": True}, {**W("a", "AA=A"), "base64": True}, {**W("a", "x"), "base64": 1}, {**W("a", "x"), "append": True}, {**W("a", "x"), "extra": None}, W("../a", "x"), W("a", "x" * 262144), W("a", b"x" * 262120), X("a", argv=["b"]), X("a\0b"), X("a", timeout_ms=3), X("a", limit=3), X("a", cwd=".."),
           X("a", env={"A=B": "c"}), X("cat", stdin="%%", stdin_base64=True), X("a", path="b"), {"op": "exec", "argv": []},
           *({"op": op, "source": "1", "path": "a", "name": "a"} for op in ("python", "shell", "javascript", "cell_close", "snapshot", "rewind", "mark", "edit", "run_steps", "exec_many", "ping", "term_open", "process_start", "trial", "Read", ""))]
    for x in bad:
        for steps in ([W("wrong", "x"), X("touch wrong"), x], [x, W("wrong", "x")]):
            for atomic in (True, False): r = vm.steps(*steps, atomic=atomic); assert "error" in r, (str(x)[:200], r)
    good = [W("wrong", "x")]
    for kw in ({"steps": []}, {}, {"steps": "x"}, {"steps": {"op": "read", "path": "a"}}, {"steps": good * 129}, {"commands": good}, {"steps": good, "limit": 0}, {"steps": good, "limit": 262145}, {"steps": good, "timeout_ms": 0}, {"steps": good, "timeout_ms": 120001}, {"steps": good, "capture": "middle"},
               {"steps": good, "atomic": 1}, {"steps": good, "dry_run": True, "atomic": False}, {"steps": good, "stop_on_error": "no"}, {"steps": good, "base64": 0}): r = vm("run_steps", **kw); assert not r["ok"] and "error" in r and "results" not in r, (kw, r)
    one = b'{"op":"write","path":"wrong","data":"x"}'
    for line in (b"[%s,]", b"[%s %s]", b"[%s", b"[,%s]", b'[%s,{"op":"read","path":"a","x":[{]}]', b'[%s,{"op":"read","path":"a"]'): n = line.count(b"%s"); eq(vm.raw(b'{"op":"run_steps","atomic":false,"steps":' + line % ((one,) * n) + b"}")["ok"], False)
    eq(vm.ls(), []); eq("error" in vm("exec_many", commands=[{"op": "exec", "cmd": "true"}]), True); eq("error" in vm("exec_many", commands=[R("a")]), True)
    eq(vm.raw(b' { "op" : "run_steps" , "steps" : [ { "path" : "a]}{[\\"" , "data" : "\\u0041", "op" : "write", "base64" : null } , { "op":"read", "offset":null, "path" : "a]}{[\\"" } ] , "id" : "z" } ')["results"][1]["stdout"], "A")


@test()
def limits_and_binary_data(vm):
    blob = ALL * 125
    for cap in ("head", "tail", "head_tail"):
        keep = {"head": blob[:7], "tail": blob[-7:], "head_tail": blob[:3] + blob[-4:]}[cap]
        r = vm.steps(W("a", blob), R("a", 3), {"op": "exec", "argv": ["cat"], "stdin": b64(blob), "stdin_base64": True}, R("a", len(blob) - 7), X("cat a >&2"), limit=7, capture=cap); a, b, c, d, e = r["results"]
        eq((b["stdout"], b["stdout_total_bytes"]), (blob[3:10], len(blob) - 3)); eq((c["stdout"], c["stdout_total_bytes"]), (keep, len(blob))); eq((d["stdout"], d["stdout_truncated"]), (blob[-7:], False)); eq((e["stderr"], e.get("stderr_split")), (keep, 3 if cap == "head_tail" else None))
    for n, limit in ((1, 262104), (2, 131032), (3, 87341), (64, 4056), (127, 2024), (128, 2008)):
        r = vm.steps(*[R("a", 3)] * n, limit=262144); eq((r["stream_limit"], len(r["results"])), (limit, n)); assert all(x["stdout"] == blob[3:3 + limit] for x in r["results"])
    # As much as fits, in and out: 256 KiB for the request, and for stdout and stderr each.
    big = random.Random(1).randbytes(262144 - 16 - len("big") - 1); r = vm.steps(W("big", big), limit=262144); eq((r["ok"], r["stream_limit"]), (True, 262104)); vm.sh("cat big big > twice")
    r = vm.steps(X("cat big; cat big >&2"), limit=262144)["results"][0]; eq((r["stdout"], r["stderr"]), (big[:262104],) * 2)
    r = vm.steps(R("twice", 100), limit=262144)["results"][0]; eq((r["stdout"], r["stdout_total_bytes"]), ((big * 2)[100:262204], 2 * len(big) - 100))
    eq("error" in vm.steps(W("big", big + b"x")), True); eq(vm.sh("sha256sum < big").split()[0], hashlib.sha256(big).hexdigest())
    # Sparse, and beyond every end.
    r = vm.steps(X("dd if=/dev/zero of=huge bs=1 count=1 seek=5368709120 2>/dev/null; printf end >> huge"), R("huge", 5368709121), R("huge", 2), R("huge", (1 << 63) - 1), limit=5)["results"]
    eq([(x["stdout"], x.get("stdout_total_bytes")) for x in r[1:]], [(b"end", None), (b"\0" * 5, 5368709122), (b"", None)])


@test()
def one_deadline(vm):
    vm.ok("write", path="x", content="before")
    for atomic in (True, False):
        t = time.time(); r = vm.steps(W("x", "after"), X("printf here; sleep 60"), W("y", ""), timeout_ms=300, stop_on_error=False, atomic=atomic); assert time.time() - t < 3
        eq((r["timed_out"], [x["code"] for x in r["results"]], r["results"][1]["stdout"], r["results"][1]["timed_out"]), (True, [0, 124], b"here", True)); eq(vm.sh("cat x; ls"), "beforex\n" if atomic else "afterx\n")
    r = vm.steps(X("sleep 0.3"), *[W("z", "")] * 100, timeout_ms=301, atomic=False); assert r["ok"] or r["timed_out"], r # may also end between steps


@test(vms=[("ubuntu", 1), ("ubuntu", 4)])
def a_leased_file_does_not_outlast_the_deadline(vm):
    vm.sh("echo x > f"); vm.ok("process_start", process=5, argv=["perl", "-e", '$SIG{IO} = "IGNORE"; open F, "+<", "f" or die; fcntl(F, 1024, 1) or die "$!"; open G, ">", "ready"; close G; sleep 1000']); vm.sh("until test -e ready; do sleep 0.01; done")
    for step in (R("f"), W("f", "y")):
        t = time.time(); r = vm.steps(W("g", "x"), step, W("h", "x"), timeout_ms=400, stop_on_error=False); dt = time.time() - t; assert 0.3 < dt < 3, dt
        eq((r["timed_out"], r["rolled_back"], [(x["code"], x["stderr"]) for x in r["results"]]), (True, True, [(0, b""), (124, b"bloodbox: f: in use by a live process\n")])); vm.sh("test ! -e g")
    vm.ok("process_close", process=5); eq(vm.out(R("f")), [b"x\n"])


@test()
def live_processes(vm):
    io = lambda data="", **kw: vm.ok("process_io", process=9, stdin=data, **kw)
    vm.ok("process_start", process=9, cmd='echo ready; while read l; do echo "$l" >> seen; echo "got $l"; done'); eq(io(wait_ms=5000, readline=True)["stdout"], "ready\n"); io("1\n", max_bytes=0); io("2\n", max_bytes=0)
    pid = vm.ok("processes")["processes"][0]["pid"]
    # With unread output in the pipe, a group that changes its files and kills it is undone, pipes included.
    for last in (X("exit 4"), R("none"), W("seen", "x")):
        r = vm.steps(W("seen", "gone"), X(f"kill -9 {pid}; while grep -q '^State:.[^Z]' /proc/{pid}/status 2>/dev/null; do :; done; echo dead"), R("seen"), last, dry_run=last["op"] == "write", stop_on_error=False); eq((r["rolled_back"], [x["stdout"] for x in r["results"][1:3]]), (True, [b"dead\n", b"gone"]))
        p = vm.ok("processes")["processes"][0]; eq((p["running"], p["pid"]), (True, pid))
    vm.sh("until grep -q 2 seen; do sleep 0.01; done"); got = ""
    for _ in range(9): got += io()["stdout"]
    eq(got, "got 1\ngot 2\n")
    eq(vm.out(W("seen", "3\n"), R("seen"), atomic=False), [b"", b"3\n"]); eq(io("4\n", wait_ms=5000)["stdout"], "got 4\n"); eq(vm.sh("cat seen"), "3\n4\n") # it goes on through a group
    vm.ok("process_close", process=9)


@test("--checkpoints")
def inside_checkpoints(vm):
    vm.steps(W("f", "0")); vm.ok("mark"); vm.steps(W("f", "1")); vm.ok("mark", name="inner")
    eq(vm.steps(W("f", "2"), X("exit 1"))["rolled_back"], True); eq(vm.out(R("f")), [b"1"]); eq(vm.out(W("f", "3"), R("f"), dry_run=True)[1], b"3"); eq(vm.out(R("f")), [b"1"])
    vm.steps(W("f", "4"), atomic=False); vm.ok("rewind", name="inner"); eq(vm.out(R("f")), [b"1"]); vm.ok("rewind"); eq(vm.out(R("f")), [b"0"]); vm.steps(W("f", "5"), X("exit 1"), atomic=False); eq(vm.out(R("f")), [b"5"])
    name = f"steps-{os.getpid()}-{random.getrandbits(32)}"; vm.ok("snapshot", name=name)
    try:
        vm.steps(W("f", "6"), X("echo t > /tmp/t")); eq(vm.steps(X("rm f"), R("f"))["rolled_back"], True); vm.ok("restore", name=name); eq(vm.out(R("f"), X("ls /tmp")), [b"5", b""])
    finally: vm.ok("delete", name=name)
    vm.ok("rewind"); eq(vm.out(R("f")), [b"0"]) # marks outlive all of it


@test()
def a_full_disk_and_full_memory(vm):
    vm.sh("echo keep > f"); free = "df -k . | tail -1 | awk '{print $4}'"; before = int(vm.sh(free))
    r = vm.steps(X(f"fallocate -l $(( ($({free}) - 64) * 1024 )) fill 2>/dev/null; dd if=/dev/zero of=rest bs=4096 2>/dev/null; true"), W("f", "x" * 200000), R("f"), stop_on_error=False)
    eq(([x["code"] for x in r["results"]], r["results"][1]["stderr"], r["results"][2]["stdout"], r["rolled_back"]), ([0, 1, 0], b"bloodbox: f: no space left on device\n", b"keep\n", True)); assert abs(int(vm.sh(free)) - before) < 1024


def alone(f): RUNS.append((f.__name__, "", f)); return f


@alone
def a_persistent_disk():
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        with Box("alpine", "--disk", f"{d}/disk") as vm: eq(vm.steps(W("wrong", "x"))["error"], "rollback needs a disposable disk: pass atomic:false with --disk"); eq(vm.out(W("f", ALL), R("f"), atomic=False)[1], ALL)
        with Box("alpine", "--disk", f"{d}/disk") as vm: eq(vm.out(R("f"), X("ls"), atomic=False), [ALL, b"f\n"])


@alone
def info_says_so():
    with Box("alpine") as vm: eq(vm.ok("info")["run_steps"], True)


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1500:], time.time() - t
    with cf.ThreadPoolExecutor(6) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests, {bad} failed"); sys.exit(bool(bad))


main()
