#!/usr/bin/env python3
"""Random use of terminals against a model of what they must do: python3 -I bench/terminal_stress.py [SECONDS] [OUT.json]
One VM after another on Alpine and Ubuntu with 1 and 4 vCPUs, all at the same time. The model knows every byte that a terminal still has to deliver, its size, the status it will end
with, and what must not be touched by it: the variable of an interpreter, the unread output of a live process, a file. All of it has to follow marks, rewinds and branches.
Some VMs are killed in the middle of a request and have to leave nothing on the host."""
import base64, collections, concurrent.futures as cf, copy, json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
b64 = lambda b: base64.b64encode(b).decode()
DATA = random.Random(1).randbytes(200_000)
ECHO = "stty raw -echo; printf R; sleep 900 & exec cat"
GIVE = "stty raw -echo; (setsid sleep 901 &); head -c {} data; exit {}"
SUM = "stty -echo; echo R; n=0; while read -r x; do case $x in s) stty size;; [0-9]*) n=$((n + x)); echo $n > sum; echo $n; test $x != 0 || exit $((n % 200));; esac; done"


class Model:
    def __init__(self): self.kind, self.due, self.end, self.n, self.size, self.v, self.pipe, self.file = "", b"", None, 0, (24, 80), "none", b"up\n", "" # due: output still to come. end: the status after it, if it ends


class VM:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def __call__(self, op, **kw): self.send(op, **kw); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def close(self, kill=False):
        if kill: self.p.kill()
        self.p.stdin.close(); code = self.p.wait(30); self.p.stdout.close(); assert kill or code == 0


def life(image, cpus, seed, until):
    rng, n = random.Random(seed), collections.Counter()
    while time.time() < until:
        vm, m, marks = VM(image, "--cpus", str(cpus)), Model(), {}; n["vms"] += 1; log = []
        vm.ok("write", path="data", content=b64(DATA), encoding="base64"); vm.ok("process_start", process=1, cmd="echo up; exec cat"); vm.ok("shell", source="v=none; sleep 902 &")

        def took(vm, m, r, data=b""):
            """One reply about the terminal: every byte, and whether it goes on."""
            assert r["ok"] and r["stderr"] == "", (image, cpus, seed, r, log[-8:]); out = base64.b64decode(r["stdout"]); n["requests"] += 1; n["bytes_out"] += len(out); n["bytes_in"] += r["input_bytes"]
            sent = data[:r["input_bytes"]]; assert len(out) == r["stdout_bytes"] and r["input_bytes"] <= len(data)
            if m.kind == "echo": m.due += sent
            elif m.kind == "sum" and m.end is None:
                assert sent == data
                for x in sent.split(b"\n")[:-1]:
                    if m.end is not None: break
                    if x == b"s": m.due += b"%d %d\r\n" % m.size
                    else: m.n += int(x); m.due += b"%d\r\n" % m.n; m.file = f"{m.n}\n"; m.end = m.n % 200 if int(x) == 0 else None
            assert m.due.startswith(out), (image, cpus, seed, m.kind, out[:80], m.due[:80], log[-8:]); m.due = m.due[len(out):]
            if not r["running"]: assert (m.due, r["code"]) == (b"", m.end), (image, cpus, seed, m.kind, m.due[:80], r["code"], m.end, log[-8:]); m.kind = ""; n["ended"] += 1
        def io(vm, m, data=b"", **kw): took(vm, m, vm("term_io", stdin=b64(data), stdin_base64=True, base64=True, **kw), data)
        def drain(vm, m):
            end = time.time() + 20
            while m.kind and (m.due or m.end is not None): assert time.time() < end, (image, cpus, seed, m.kind, m.due[:80], m.end, log[-8:]); io(vm, m, wait_ms=2000, limit=rng.choice((999, 16384, 262144)))
        def rest(vm, m):
            """Everything beside the terminal, once there is none."""
            assert vm.ok("info")["state"] == "ready"; assert vm.ok("shell", source="echo $v")["stdout"] == m.v + "\n", log[-8:]
            want = ["902"]; look = lambda: sorted(vm.ok("exec", cmd="for p in $(grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null); do tr '\\0' ' ' < ${p%comm}cmdline | cut -d' ' -f2; done")["stdout"].split()); got = look(); end = time.time() + 1
            while not got and time.time() < end: got = look() # the one of the interpreter may still be about to start. Any other is a mistake at once
            assert got == want, (image, cpus, seed, got, log[-8:]); assert vm.ok("exec", cmd="cat sum 2>/dev/null; true")["stdout"] == m.file, log[-8:]
            if rng.random() < .5: got = vm.ok("process_io", process=1, wait_ms=100 if m.pipe else 0)["stdout"].encode(); assert got == m.pipe, (got, m.pipe); m.pipe = b""
            if rng.random() < .5: m.v = str(rng.randrange(999)); vm.ok("shell", source=f"v={m.v}")
            n["checks"] += 1
        def step(vm, m):
            what = rng.choice(("open", "open", "check") if not m.kind else ("io", "io", "io", "io", "size", "other", "close", "drain")); log.append((what, m.kind, len(m.due), m.end))
            if what == "open":
                m.kind, m.n, m.end, m.size = rng.choice(("echo", "give", "sum")), 0, None, rng.choice(((24, 80), (rng.randrange(2, 300), rng.randrange(2, 300)))); kw = {} if m.size == (24, 80) else {"rows": m.size[0], "cols": m.size[1]}; cmd = ECHO; m.due = b"R"; n["opened"] += 1
                if m.kind == "give": k = rng.choice((0, 5, 5000, len(DATA))); m.end = rng.randrange(256); m.due = DATA[:k]; cmd = GIVE.format(k, m.end)
                if m.kind == "sum": cmd = SUM; m.due = b"R\r\n"
                took(vm, m, vm("term_open", cmd=cmd, base64=True, limit=rng.choice((1, 1000, 16384)), wait_ms=rng.choice((0, 25, 1000)), **kw)); end = time.time() + 20
                while m.kind in ("echo", "sum") and m.due: assert time.time() < end; io(vm, m, wait_ms=1000) # it has set its mode
            elif what == "io":
                data = b"" if m.kind == "give" else b"".join(rng.choice((b"s", b"%d" % rng.randrange(1, 99), b"%d" % rng.randrange(1, 99), b"0" if rng.random() < .3 else b"7")) + b"\n" for _ in range(rng.randrange(4))) if m.kind == "sum" else rng.randbytes(rng.choice((0, 1, 7, 300, 9000, 60000)))
                if m.kind == "sum" and m.end is not None: data = b""
                io(vm, m, data, wait_ms=rng.choice((0, 1, 25, 200)), limit=rng.choice((1, 80, 5000, 16384, 262144)))
            elif what == "size": # BusyBox takes 1 for unknown
                if m.kind == "sum" and m.end is None: drain(vm, m); m.size = (rng.randrange(2, 300), rng.randrange(2, 300)); io(vm, m, b"s\n", rows=m.size[0], cols=m.size[1], wait_ms=500)
            elif what == "other": r = rng.choice((lambda: vm("exec", cmd="echo x > sum"), lambda: vm("term_open", cmd="echo x > sum"), lambda: vm("shell", source="v=bad"), lambda: vm("process_io", process=1), lambda: vm("write", path="sum", content="x"), lambda: vm("trial", language="exec", cmd="true")))(); assert not r["ok"] and r["errno"] == 16; assert vm.ok("info")["state"] == "terminal"; n["refused"] += 1
            elif what == "close":
                if m.kind == "sum": drain(vm, m) # what it does with a file has to be over
                if m.kind: vm.ok("term_close"); m.kind = ""; n["closed"] += 1; rest(vm, m)
            elif what == "drain": drain(vm, m)
            else: rest(vm, m)
        try:
            for turn in range(rng.randrange(20, 120)):
                if time.time() > until: break
                x = rng.random()
                if x < .06 and len(marks) < 4:
                    if m.kind == "sum": drain(vm, m)
                    k = f"m{turn}"; vm.ok("mark", name=k); marks[k] = copy.copy(m); n["marks"] += 1; log.append(("mark", k))
                elif x < .14 and marks: k = rng.choice(list(marks)); vm.ok("rewind", name=k); m = copy.copy(marks[k]); n["rewinds"] += 1; log.append(("rewind", k)); assert vm.ok("info")["state"] == ("terminal" if m.kind else "ready")
                elif x < .16 and marks: k = rng.choice(list(marks)); vm.ok("unmark", name=k); del marks[k]
                elif x < .19:
                    if m.kind == "sum": drain(vm, m)
                    name = f"tstress-{os.getpid()}-{seed}-{turn}"; vm.ok("snapshot", name=name)
                    try:
                        b, bm = VM(image, "--from", name), copy.copy(m); n["branches"] += 1; log.append(("branch",))
                        for _ in range(rng.randrange(1, 10)): step(b, bm)
                        drain(b, bm); b.close()
                    finally: vm.ok("delete", name=name)
                else: step(vm, m)
            if rng.random() < .3:
                if not m.kind: vm.send("term_open", cmd=ECHO, wait_ms=500)
                else: vm.send("term_io", stdin="x" * 50000, wait_ms=500)
                time.sleep(rng.random() * .02); vm.close(kill=True); n["killed"] += 1
            else: drain(vm, m); vm.close()
        except BaseException: vm.p.kill(); raise
    return n


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 45; before = set(os.listdir(TOP / "build/tmp")); total = collections.Counter(); seed = int(time.time())
    with cf.ThreadPoolExecutor(8) as ex:
        for n in ex.map(lambda a: life(*a), [(i, c, seed + k, time.time() + secs) for k, (i, c) in enumerate([(i, c) for i in ("alpine", "ubuntu") for c in (1, 4)] * 2)]): total += n
    left = set(os.listdir(TOP / "build/tmp")) - before; assert not left, left
    out = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "seconds": secs, "seed": seed, "differences": 0, "files_left": 0, **dict(sorted(total.items()))}
    print(json.dumps(out)); len(sys.argv) > 2 and pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=1) + "\n")


main()
