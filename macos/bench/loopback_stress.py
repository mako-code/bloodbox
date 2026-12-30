#!/usr/bin/env python3
"""Random TCP in the guest against a model of what it must do: python3 -I bench/loopback_stress.py [SECONDS] [OUT.json]
One VM after another on Alpine and Ubuntu with 1 and 4 vCPUs, all at the same time. The model knows every byte that each connection still has to deliver, its counters and which sides are closed,
and next to them the variable of an interpreter and the unread output of a live process. All of it has to follow marks, rewinds and branches.
Some VMs are killed in the middle of a request and have to leave nothing on the host."""
import base64, collections, concurrent.futures as cf, copy, json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
b64 = lambda b: base64.b64encode(b).decode()
DATA = random.Random(1).randbytes(300_000)
PERL = """use Socket; socket(S, PF_INET, SOCK_STREAM, 0); setsockopt(S, SOL_SOCKET, SO_REUSEADDR, 1); bind(S, sockaddr_in($ARGV[0], INADDR_LOOPBACK)) or die; listen(S, 64); $SIG{CHLD} = 'IGNORE';
while (1) { accept(C, S) or next; if (!fork) { $SIG{CHLD} = 'DEFAULT'; open(STDIN, '<&C'); open(STDOUT, '>&C'); close(S); close(C); exec('/bin/sh', '-c', $ARGV[1]) } close(C) }"""
KINDS = {7001: "cat", 40002: "cat data", 7003: "printf hi; cat; printf bye"} # port 40002 is one that outgoing connections could get as their own


class Conn:
    def __init__(self, port): self.port, self.sent, self.received, self.eof, self.shut, self.due, self.ends = port, 0, 0, False, False, {7001: b"", 40002: DATA, 7003: b"hi"}[port], port == 40002


class Model:
    def __init__(self): self.conns, self.v, self.pipe = {}, "none", "up\n"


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
        vm.ok("write", path="data", content=b64(DATA), encoding="base64"); vm.ok("process_start", process=1, cmd="echo up; exec cat"); vm.ok("shell", source="v=none")
        for i, (port, what) in enumerate(KINDS.items()): vm.ok("process_start", process=10 + i, argv=["nc", "-lk", "-p", str(port), "-e", "sh", "-c", what] if image == "alpine" else ["perl", "-e", PERL, str(port), what]); assert not vm.ok("wait_port", port=port)["timed_out"]
        where = lambda: (image, cpus, seed, log[-8:])
        def io(vm, m, id, data=b"", shut=False, read=True, **kw):
            c = m.conns[id]; r = vm("stream", connection=id, stdin=b64(data), stdin_base64=True, base64=True, shutdown=shut, receive=read, **kw); n["requests"] += 1
            if data and c.shut: assert not r["ok"] and r["errno"] == 32, (r, where()); n["refused"] += 1; return
            if not r["ok"]: assert c.port == 40002 and (data or c.sent) and r["errno"] in (32, 104), (str(r)[:300], where()); c.port = 0; n["broken"] += 1; return # it never reads, and closes when it has sent all
            out, took = base64.b64decode(r["stdout"]), r["input_bytes"]; n["bytes_in"] += took; n["bytes_out"] += len(out); assert took <= len(data) and (read or not out) and len(out) == r["stdout_bytes"], where()
            c.sent += took; c.received += len(out)
            if c.port != 40002: c.due += data[:took]
            if shut and took == len(data) and not c.shut: c.shut = True; c.due += b"bye" if c.port == 7003 else b""; c.ends = True
            assert c.due.startswith(out), (out[:60], c.due[:60], where()); c.due = c.due[len(out):]
            if r["read_eof"]: assert c.ends and not c.due, (c.port, len(c.due), where()); c.eof = True
            assert (r["write_closed"], c.eof <= r["read_eof"]) == (c.shut, True), (r["write_closed"], c.shut, where())
        def drain(vm, m, id):
            c, end = m.conns[id], time.time() + 20
            while c.port and (c.due or (c.ends and not c.eof)): assert time.time() < end, (c.port, len(c.due), where()); io(vm, m, id, wait_ms=2000, limit=rng.choice((999, 16384, 262144)))
        def check(vm, m):
            got = {c["connection"]: (c["port"], c["sent"], c["received"], c["read_eof"], c["write_closed"]) for c in vm.ok("connections")["connections"]}
            assert set(got) == set(m.conns) and all(got[i] == (c.port, c.sent, c.received, c.eof, c.shut) for i, c in m.conns.items() if c.port), (got, where()); n["checks"] += 1
        def step(vm, m):
            what = rng.choice(("open", "open", "io", "io", "io", "io", "io", "tcp", "tcp", "close", "drain", "check", "other", "late")); live = list(m.conns); log.append(what)
            if what == "open":
                id = rng.choice((rng.randrange(1, 1 << 48), rng.choice(live or [5]))); port = rng.choice(list(KINDS)); r = vm("connect", connection=id, port=port)
                want = 17 if id in m.conns else 24 if len(m.conns) == 16 else None
                if want: assert not r["ok"] and r["errno"] == want, (r, where()); n["refused"] += 1
                else: assert r["ok"] and r["running"], (r, where()); m.conns[id] = Conn(port); n["connections"] += 1
            elif what == "tcp":
                port, data, limit = rng.choice(list(KINDS)), rng.randbytes(rng.choice((0, 1, 5000, 200_000))), rng.choice((1, 5000, 262144)); r = vm("tcp", port=port, stdin=b64(data), stdin_base64=True, base64=True, limit=limit); n["exchanges"] += 1
                want = {7001: data, 40002: DATA, 7003: b"hi" + data + b"bye"}[port]; out = base64.b64decode(r["stdout"])
                if port == 40002 and data and not r["ok"]: assert r["errno"] in (32, 104) and want.startswith(out), (str(r)[:300], where()); return
                assert r["ok"] and r["code"] == 0 and out == want[:limit] and r["stdout_truncated"] == (len(want) > limit), (str(r)[:300], port, len(data), limit, where())
            elif what == "late": r = vm.ok(rng.choice(("wait_port", "tcp")), port=rng.choice((7999, 45000)), timeout_ms=rng.choice((1, 20))); assert r["timed_out"], where(); n["timed_out"] += 1
            elif what == "check": check(vm, m)
            elif what == "other":
                x = rng.randrange(4); n["other"] += 1
                if x == 0: assert vm.ok("shell", source="echo $v")["stdout"] == m.v + "\n", where(); m.v = str(rng.randrange(999)); vm.ok("shell", source=f"v={m.v}")
                elif x == 1: got = vm.ok("process_io", process=1, wait_ms=100 if m.pipe else 0)["stdout"]; assert got == m.pipe, where(); m.pipe = ""
                elif x == 2: r = vm("run_steps", steps=[{"op": "exec", "cmd": "kill -9 -1"}, {"op": "exec", "cmd": "exit 1"}]); assert r["rolled_back"], (r, where())
                else: vm.ok("term_open", argv=["cat"], wait_ms=0); r = vm("connections"); assert not r["ok"] and r["errno"] == 16; vm.ok("term_close")
            elif live:
                id = rng.choice(live); c = m.conns[id]
                if what == "close": vm.ok("disconnect", connection=id); del m.conns[id]; n["closed"] += 1
                elif c.port == 0: return
                elif what == "drain": drain(vm, m, id)
                else: io(vm, m, id, rng.randbytes(rng.choice((0, 0, 1, 300, 9000, 150_000))) if len(c.due) < 1 << 20 else b"", shut=rng.random() < .1, read=rng.random() < .8, wait_ms=rng.choice((0, 1, 25)), limit=rng.choice((1, 80, 5000, 262144)))
        try:
            for turn in range(rng.randrange(20, 160)):
                if time.time() > until: break
                x = rng.random()
                if x < .05 and len(marks) < 4: k = f"m{turn}"; vm.ok("mark", name=k); marks[k] = copy.deepcopy(m); n["marks"] += 1; log.append(("mark", k))
                elif x < .11 and marks: k = rng.choice(list(marks)); vm.ok("rewind", name=k); m = copy.deepcopy(marks[k]); n["rewinds"] += 1; log.append(("rewind", k))
                elif x < .13 and marks: k = rng.choice(list(marks)); vm.ok("unmark", name=k); del marks[k]
                elif x < .15:
                    name = f"lstress-{os.getpid()}-{seed}-{turn}"; vm.ok("snapshot", name=name)
                    try:
                        b, bm = VM(image, "--from", name), copy.deepcopy(m); n["branches"] += 1; log.append("branch")
                        for _ in range(rng.randrange(1, 12)): step(b, bm)
                        for i in bm.conns: drain(b, bm, i)
                        check(b, bm); b.close()
                    finally: vm.ok("delete", name=name)
                else: step(vm, m)
            if rng.random() < .3: vm.send("tcp", port=7001, stdin="x" * 900_000, limit=262144); time.sleep(rng.random() * .02); vm.close(kill=True); n["killed"] += 1
            else:
                for i in m.conns: drain(vm, m, i)
                check(vm, m); vm.close()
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
