#!/usr/bin/env python3
"""Random checkpoints under live processes: python3 -I bench/process_stress.py [SECONDS] [OUT.json]

One VM per image and CPU count, all at the same time. In each run an echo, a counter that never waits, a writer to disk and a tree that keeps forking,
while ordinary commands succeed, fail, time out and leave daemons behind, and marks, rewinds, groups and named snapshots come in random order.
The model of a VM is what each stream has to deliver next. It is copied with every mark and put back with every rewind, so one byte that is lost,
repeated or kept from an abandoned branch, or one process too many or too few, ends the run with an error."""
import base64, collections, concurrent.futures as cf, copy, json, os, pathlib, random, statistics, subprocess, sys, time

BB = str(pathlib.Path(__file__).resolve().parent.parent / "build/bloodbox")
SECONDS, OUT = float(sys.argv[1]) if len(sys.argv) > 1 else 60, sys.argv[2] if len(sys.argv) > 2 else None
COUNT = b"".join(b"%d\n" % i for i in range(6_000_000))
COUNTER = "awk 'BEGIN { for (i = 0; ; i++) print i }'"
WRITER = "i=0; while :; do echo $i >> log.%d; echo $i; i=$((i+1)); done"
FORKER = "while :; do (setsid sleep 0.02 &); (true &); sleep 0.005; done"
DAEMON = "(setsid sleep 100 >/dev/null 2>&1 &); sleep 100 & "


class VM:
    def __init__(self, image, cpus):
        self.rng, self.n, self.next = random.Random(f"{image}{cpus}{os.getpid()}"), collections.Counter(), 1
        self.ms, self.bytes, self.names = collections.defaultdict(list), 0, []
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", "--cpus", str(cpus), "--mem", "512", image], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.cpus = cpus; self.live, self.marks = {}, {} # live: id -> [kind, state]; echo: bytes under way, others: offset into COUNT

    def __call__(self, op, ok=True, **kw):
        t = time.perf_counter()
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline())
        self.ms[op].append((time.perf_counter() - t) * 1000)
        assert ok is None or r["ok"] == ok, (op, str(kw)[:300], str(r)[:600]); return r

    def start(self, kind):
        i, self.next = self.next, self.next + 1
        self("process_start", process=i, cmd={"echo": "cat", "count": COUNTER, "write": WRITER % i, "fork": FORKER}[kind]); self.live[i] = [kind, b"" if kind == "echo" else 0]; self.n["started"] += 1

    def io(self, i):
        kind, at = self.live[i]; rng = self.rng
        data = rng.randbytes(rng.choice((0, 1, 300, 5000, 200000))) if kind == "echo" and len(at) < 400000 else b""
        r = self("process_io", process=i, base64=True, stdin=base64.b64encode(data).decode(), stdin_base64=True, wait_ms=rng.choice((0, 0, 1, 5)), limit=rng.choice((1, 100, 4096, 65536, 262144)), readline=kind != "echo" and rng.random() < .2)
        out = base64.b64decode(r["stdout"]); self.bytes += len(out) + r["input_bytes"]
        assert r["running"] and not r["stderr_bytes"] and not r["stdout_eof"], str(r)[:300]
        if kind == "echo": at += data[:r["input_bytes"]]; assert at.startswith(out), "echo"; self.live[i][1] = at[len(out):]
        elif kind != "fork": assert COUNT.startswith(out, at), (kind, at, out[:60]); self.live[i][1] = at + len(out)

    def same(self): # exactly the processes of the model, and no others in the guest
        got = {p["process"] for p in self("processes")["processes"]}; assert got == set(self.live), (got, set(self.live))

    def step(self):
        rng = self.rng; kind = rng.choices(("io", "run", "mark", "rewind", "snapshot", "restore", "group", "pause", "churn", "log", "stale"), (50, 14, 6, 9, 1, 1.5, 4, 4, 5, 2, 2))[0]
        ids = list(self.live)
        if kind == "io" and ids: self.io(rng.choice(ids))
        elif kind == "run":
            cmd, code, t = rng.choice((("true", 0, 5000), ("exit 9", 9, 5000), (DAEMON + "exit 4", 4, 5000), (DAEMON + "sleep 100", 124, 30), ("head -c 300000 /dev/urandom > junk; sync; rm junk", 0, 9000)))
            r = self("exec", cmd=cmd, timeout_ms=t); assert r["code"] == code, r
        elif kind == "mark" and len(self.marks) < 6:
            name = f"m{self.next}"; self.next += 1; self("mark", name=name); self.marks[name] = copy.deepcopy(self.live)
        elif kind == "rewind" and self.marks:
            name = rng.choice(list(self.marks)); self("rewind", name=name); self.live = copy.deepcopy(self.marks[name]); self.same()
            if rng.random() < .5: self("unmark", name=name); del self.marks[name]
        elif kind == "snapshot" and len(self.names) < 2:
            name = f"stress-{os.getpid()}-{self.cpus}-{self.next}"; self.next += 1; self("snapshot", name=name); self.names.append((name, copy.deepcopy(self.live)))
        elif kind == "restore" and self.names:
            name, live = rng.choice(self.names); self("restore", name=name); self.live = copy.deepcopy(live); self.same()
            if rng.random() < .4: self.names.remove((name, live)); self("delete", name=name)
        elif kind == "group":
            r = self("exec_many", ok=None, commands=[{"cmd": "echo x > group"}, {"cmd": rng.choice(("kill -9 -1", DAEMON + "true"))}, {"cmd": "exit 1"}]); assert r["rolled_back"], r; self.same()
            assert self("exec", cmd="test ! -e group")["code"] == 0
        elif kind == "pause" and ids:
            i = rng.choice(ids); assert self("process_signal", process=i, action="pause")["paused"]
            self.io(i); assert not self("process_signal", process=i, action="resume")["paused"]
        elif kind == "churn":
            if ids and (len(ids) >= 7 or rng.random() < .5): i = rng.choice(ids); self("process_close", process=i); del self.live[i]
            else: self.start(rng.choice(("echo", "count", "write", "fork")))
        elif kind == "log":
            for i in [i for i in ids if self.live[i][0] == "write"][:1]: assert self("exec", cmd=f"head -n -1 log.{i} | awk '$1 != NR - 1 {{ exit 1 }}'")["code"] == 0, "log"
        elif kind == "stale": self("process_io", ok=False, process=(1 << 48) - self.next); self("process_close", process=(1 << 48) - self.next)
        else: return
        self.n[kind] += 1

    def finish(self):
        for i in list(self.live): self("process_close", process=i)
        n = self("exec", cmd='for d in /proc/[0-9]*; do if [ -O "$d" ]; then echo; fi; done')["stdout"].count("\n"); assert n == 1, f"{n - 1} processes left"
        for name, _ in self.names: self("delete", name=name)
        self.p.stdin.close(); assert self.p.wait(20) == 0


def go(where):
    vm, end = VM(*where), time.monotonic() + SECONDS
    try:
        for kind in ("echo", "count", "write", "fork"): vm.start(kind)
        while time.monotonic() < end: vm.step()
        vm.finish()
    except Exception as e:
        vm.p.kill(); [subprocess.run([BB, "delete", where[0], name]) for name, _ in vm.names]; return where, dict(vm.n), f"{type(e).__name__}: {e}"
    return where, {"steps": sum(vm.n.values()), **vm.n, "mib_checked": round(vm.bytes / 2**20), "p50_p99_ms": {k: [round(statistics.median(v), 2), round(sorted(v)[len(v) * 99 // 100], 2)] for k, v in sorted(vm.ms.items())}}, None


with cf.ThreadPoolExecutor(4) as ex: rows = list(ex.map(go, [(i, c) for i in ("alpine", "ubuntu") for c in (1, 4)]))
for (image, cpus), result, err in rows: print("FAIL" if err else "ok  ", image, cpus, "vCPU", json.dumps(result), err or "")
if OUT: pathlib.Path(OUT).write_text(json.dumps({"seconds": SECONDS, **{f"{i} {c} vCPU": r for (i, c), r, _ in rows}}, indent=1) + "\n")
sys.exit(any(e for *_, e in rows))
