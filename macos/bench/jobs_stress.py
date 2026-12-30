#!/usr/bin/env python3
"""Random work with background jobs against a model: python3 -I bench/jobs_stress.py [SECONDS] [WORKERS] [OUT.json]
Every job writes numbered lines, so that each tail tells whether it is a piece of the whole, and how much came before it. The slots, their states, saved levels, branches and what the
processes themselves see are compared after each step. Some VMs are killed in the middle of a wait or a rollback."""
import array, collections, concurrent.futures as cf, json, os, pathlib, random, signal, socket, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
SECONDS, WORKERS = float(sys.argv[1]) if len(sys.argv) > 1 else 45, int(sys.argv[2]) if len(sys.argv) > 2 else 8
KINDS = {"slow": "i=0; while :; do i=$((i+1)); printf '%08d\\n' $i; test ! -e e{slot} || exit {code}; sleep 0.003; done", "flood": "awk 'BEGIN {{ for (i = 1; ; i++) printf \"%08d\\n\", i % 100000000 }}'",
         "short": "awk 'BEGIN {{ for (i = 1; i <= {n}; i++) printf \"%08d\\n\", i }}'; exit {code}", "tree": "(setsid sh -c 'while :; do sleep 0.01; done' &); (sleep 1000 &); i=0; while :; do i=$((i+1)); printf '%08d\\n' $i; test ! -e e{slot} || exit {code}; sleep 0.003; done"}
count = collections.Counter()


class VM:
    def __init__(self, image, *opts, fds=()):
        self.image = image; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()]); end.close(); count["VMs"] += 1
    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def raw(self, op, **kw): self.send(op, **kw); return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): r = self.raw(op, **kw); assert r["ok"], (op, kw, r); return r
    def template(self): n = self("template")["fd_count"]; fds = list(array.array("i", b"".join(c[2] for c in self.sock.recvmsg(16, socket.CMSG_SPACE(64))[1]))); assert len(fds) == n; return fds
    def end(self, kill):
        if kill: self.p.send_signal(signal.SIGKILL); count["killed"] += 1
        else: self.p.stdin.close()
        self.p.wait(30); self.p.stdout.close(); self.sock.close()


def lines(r, j): # the tail must be lines n, n+1, ... that end at the total
    s, total = r["stdout"].encode(), r["stdout_total_bytes"]; assert len(s) == r["stdout_bytes"] and r["stdout_truncated"] == (total > len(s)); at = total - len(s); skip = -at % 9; body = s[skip:]; first = (at + skip) // 9 + 1
    for k in range(0, len(body) // 9 * 9, 9): assert int(body[k:k + 9]) == (first + k // 9) % 100000000, (j, total, len(s), body[k:k + 9], first + k // 9)
    count["lines checked"] += len(body) // 9; assert r["stderr_total_bytes"] == 0, r
def check(vm, m, r):
    jobs = {j["slot"]: j for j in vm("jobs")["jobs"]}; assert set(jobs) == set(m), (jobs, m); count["checks"] += 1
    for slot, j in m.items():
        if j["paused"]: assert jobs[slot]["paused"] and jobs[slot]["running"], (jobs[slot], j)
        x = vm("job_poll", slot=slot, limit=r.choice((1, 40, 5000, 65536)), wait_ms=20000 if j["kind"] == "short" and not j["paused"] else 0); lines(x, j); assert x["paused"] == j["paused"]; total = x["stdout_total_bytes"]; assert total >= j["least"], (total, j)
        if j["paused"] and j["frozen"] is not None: assert total == j["frozen"], (total, j)
        if j["kind"] == "short" and not j["paused"]: assert (x["running"], x.get("code"), total) == (False, j["code"], j["n"] * 9), (x, j)
        elif j["kind"] != "short": assert x["running"], (x, j)
        j["least"] = total
        if j["paused"]: j["frozen"] = total
def copy(m): return {k: dict(v) for k, v in m.items()}


def step(vm, m, r):
    x, slot = r.random(), r.randrange(1, 9); j = m.get(slot)
    if x < .4 and not j or not m:
        j = {"kind": r.choice(("slow", "slow", "short", "short", "tree", "flood")), "n": r.choice((0, 1, 100, 7281, 7282, 30000)), "code": r.randrange(1, 100), "paused": False, "frozen": None, "least": 0, "slot": slot}
        if j["kind"] == "flood" and sum(k["kind"] == "flood" for k in m.values()) > 1: j["kind"] = "slow"
        vm("exec", cmd=f"rm -f e{slot}"); vm("job_start", slot=slot, cmd=KINDS[j["kind"]].format(**j)); m[slot] = j; count["started"] += 1
    elif j and x < .55:
        if j["kind"] == "short": return
        if j["paused"]: vm("job_resume", slot=slot); j.update(paused=False, frozen=None); count["resumed"] += 1
        else: vm("job_pause", slot=slot); j["paused"] = True; count["paused"] += 1
    elif j and x < .75: s = vm("job_stop", slot=slot, limit=r.choice((1, 65536))); lines(s, j); assert not s["running"] and s["code"] in (137, j["code"]) and s["stdout_total_bytes"] >= j["least"], (s, j); del m[slot]; count["stopped"] += 1
    elif j and j["kind"] in ("slow", "tree") and not j["paused"]: vm("exec", cmd=f"touch e{slot}"); s = vm("job_poll", slot=slot, wait_ms=20000); lines(s, j); assert (s["running"], s["code"]) == (False, j["code"]), (s, j); vm("job_stop", slot=slot); del m[slot]; count["ended by themselves"] += 1
    elif x < .9: n = r.randrange(5000); s = vm("exec", cmd=f"seq {n} | tail -n 1; (setsid sleep 1000 &); exit 3"); assert (s["stdout"].strip(), s["code"]) == (str(n) if n else "", 3), s; count["commands"] += 1
    else: vm("advance", timeout_ms=r.randrange(1, 30)); count["advanced"] += 1


def worker(seed):
    r, end = random.Random(seed), T0 + SECONDS
    while time.time() < end:
        vm, m, stack, kids = VM(r.choice(("alpine", "ubuntu")), "--cpus", r.choice("1248")), {}, [], []
        for _ in range(r.randrange(10, 120)):
            if time.time() > end: break
            x = r.random()
            if x < .72: step(vm, m, r)
            elif x < .8 and len(stack) < 8: check(vm, m, r); stack.append((vm("savepoint")["ticket"], copy(m))); count["savepoints"] += 1
            elif x < .88 and stack: t, m = stack.pop(); vm("rollback", ticket=t); count["rollbacks"] += 1; check(vm, m, r)
            elif x < .9 and stack: vm("release", ticket=stack.pop()[0]); count["releases"] += 1
            elif x < .94:
                fds = vm.template(); kid, mine = VM(vm.image, fds=fds), copy(m); [os.close(f) for f in fds]; count["branches"] += 1; check(kid, mine, r); [step(kid, mine, r) for _ in range(4)]; check(kid, mine, r); kids.append((kid, mine))
            else: check(vm, m, r)
        check(vm, m, r)
        for kid, mine in kids: check(kid, mine, r); kid.end(r.random() < .4)
        for slot in list(m): vm("job_stop", slot=slot)
        left = vm("exec", cmd="ls /proc/1/task | wc -l; for d in /proc/[0-9]*; do [ ! -O $d ] || echo; done | wc -l")["stdout"].split(); assert left[0] == "1" and int(left[1]) <= 3, left # no thread, no process
        if r.random() < .5: vm("job_start", slot=1, cmd="yes"); vm.send("job_poll", slot=1, wait_ms=60000); time.sleep(r.random() / 50); vm.end(True)
        elif stack: vm.send("rollback", ticket=stack[-1][0]); vm.end(True)
        else: vm.end(False)


before, T0 = set(os.listdir(TOP / "build/tmp")), time.time()
with cf.ThreadPoolExecutor(WORKERS) as ex: list(ex.map(worker, range(1, WORKERS + 1)))
left = set(os.listdir(TOP / "build/tmp")) - before; assert not left, left
out = {"date": time.strftime("%Y-%m-%d"), "seconds": round(time.time() - T0, 1), "workers": WORKERS, "differences": 0, "files_left": 0, **dict(sorted(count.items()))}; print(json.dumps(out))
if len(sys.argv) > 3: pathlib.Path(sys.argv[3]).write_text(json.dumps(out, indent=1) + "\n")
