#!/usr/bin/env python3
"""Random savepoints against a model of what the VM must contain: python3 -I bench/savepoints_stress.py [SECONDS] [OUT.json]
One VM after another on Alpine and Ubuntu with 1 and 4 vCPUs, booted or from the prepared snapshot, eight at the same time. The model knows the content of files on disk and in RAM, the variables of an
interpreter and of a live process, unread bytes in a pipe and in a socket, the terminal, and the stack of levels with the tickets. Atomic groups, trials, marks below the stack, snapshots, branches and requests
that must be refused are mixed in. Some VMs are killed in the middle of a rollback and have to leave nothing on the host."""
import collections, concurrent.futures as cf, copy, hashlib, json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
PERL = """use Socket; socket(S, PF_INET, SOCK_STREAM, 0); setsockopt(S, SOL_SOCKET, SO_REUSEADDR, 1); bind(S, sockaddr_in($ARGV[0], INADDR_LOOPBACK)) or die; listen(S, 64); $SIG{CHLD} = 'IGNORE';
while (1) { accept(C, S) or next; if (!fork) { $SIG{CHLD} = 'DEFAULT'; open(STDIN, '<&C'); open(STDOUT, '>&C'); close(S); close(C); exec('/bin/sh', '-c', $ARGV[1]) } close(C) }"""
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()


class Model:
    def __init__(self): self.files, self.n, self.p, self.pipe, self.wire, self.tty, self.typed = {}, 0, 0, "", "", False, 0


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
        start = ("--cpus", str(cpus)) if rng.random() < .7 else ("--snapshot",); vm, m, marked, stack, last, log = VM(image, *start), Model(), None, [], 0, []; n["vms"] += 1
        vm.ok("shell", source="n=0"); vm.ok("process_start", process=1, cmd="n=0; while read -r x; do echo $n; n=$x; done"); vm.ok("process_start", process=2, argv=["nc", "-lk", "-p", "7001", "-e", "cat"] if image == "alpine" else ["perl", "-e", PERL, "7001", "cat"])
        assert not vm.ok("wait_port", port=7001)["timed_out"]; vm.ok("connect", connection=1, port=7001); where = lambda: (image, start, seed, log[-12:])
        def until_all(get, want):
            out, end = "", time.time() + 20
            while len(out) < len(want): out += get(); assert time.time() < end, (out[-80:], want[-80:], where())
            assert out == want, (out[-80:], want[-80:], where())
        def drain(vm, m):
            until_all(lambda: vm.ok("process_io", process=1, wait_ms=1000)["stdout"], m.pipe); m.pipe = ""; until_all(lambda: vm.ok("stream", connection=1, wait_ms=1000)["stdout"], m.wire); m.wire = ""
        def check(vm, m):
            n["checks"] += 1
            if m.tty: k = rng.randrange(1, 1 << 30); until_all(lambda r=[vm.ok("term_io", stdin=f"{k}\n", wait_ms=1000)["stdout"]]: r.pop() if r else vm.ok("term_io", wait_ms=1000)["stdout"], f"was {m.typed}>"); m.typed = k; assert vm("exec", cmd="true").get("errno") == 16; return
            got = vm.ok("exec", cmd="sha256sum f* /tmp/f* 2>/dev/null; true")["stdout"]; assert dict(reversed(l.split()) for l in got.splitlines()) == {k: v for k, v in m.files.items()}, (got, m.files, where())
            assert vm.ok("shell", source="echo $n")["stdout"] == f"{m.n}\n", where()
            if rng.random() < .3: drain(vm, m)
        def step(vm, m, inside=False):
            what = rng.choice(("file", "file", "file", "shell", "pipe", "wire", "tty", "check", "atomic", "trial")); log.append(what); k = rng.randrange(1, 1 << 30); n["changes"] += 1
            if what == "tty":
                if m.tty: vm.ok("term_close"); m.tty = False
                else: until_all(lambda r=[vm.ok("term_open", cmd="stty -echo; n=0; printf 'at>'; while read -r x; do printf 'was %s>' $n; n=$x; done", wait_ms=1000)["stdout"]]: r.pop() if r else vm.ok("term_io", wait_ms=1000)["stdout"], "at>"); m.tty, m.typed = True, 0
            elif m.tty or what == "check": check(vm, m)
            elif what == "file":
                path, text = rng.choice(("f1", "f2", "f3", "/tmp/f4", "/tmp/f5")), f"{k} " * rng.choice((1, 400, 30_000, 200_000)); same = rng.random() < .2 and m.files.get(path)
                if same: vm.ok("exec", cmd=f"cat {path} > /tmp/same; cat /tmp/same > {path}; rm /tmp/same") # the same content once more
                else: r = vm.ok("exec", cmd=f"cat > {path}", stdin=text); assert r["code"] == 0, r; m.files[path] = sha(text)
            elif what == "shell": assert vm.ok("shell", source=f"echo $n; n={k}")["stdout"] == f"{m.n}\n", where(); m.n = k
            elif what == "pipe" and len(m.pipe) < 30_000: r = vm.ok("process_io", process=1, stdin=f"{k}\n", wait_ms=0); m.pipe += f"{m.p}\n"; m.p = k; assert m.pipe.startswith(r["stdout"]), where(); m.pipe = m.pipe[len(r["stdout"]):]
            elif what == "wire" and len(m.wire) < 100_000: t = f"{k} " * rng.choice((1, 900)); assert vm.ok("stream", connection=1, stdin=t, receive=False)["input_bytes"] == len(t); m.wire += t
            elif what == "atomic": bad = rng.random() < .6; r = vm("run_steps", steps=[{"op": "write", "path": "f1", "data": f"{k}"}, {"op": "shell", "source": f"n={k}"}, {"op": "exec", "cmd": f"echo x > /tmp/f4; {'kill -9 -1; exit 1' if bad else 'true'}"}]); n["atomic"] += 1; assert r["rolled_back"] == bad == (not r["ok"]), (r, where()); bad or (m.files.update({"f1": sha(f"{k}"), "/tmp/f4": sha("x\n")}), setattr(m, "n", k))
            elif what == "trial": r = vm.ok("trial", language="exec", cmd="rm -rf f* /tmp/f*; kill -9 -1") if rng.random() < .5 else vm.ok("trial", language="shell", source=f"n={k}; rm -f f*; echo $n"); assert r["code"] in (0, 137), r; n["trials"] += 1
        def push(): r = vm("savepoint"); assert r["ok"] and r["savepoint_depth"] == len(stack) + 1 and r["ticket"] > last, (r, where()); stack.append((r["ticket"], copy.deepcopy(m))); n["savepoints"] += 1; log.append(("save", len(stack))); return r["ticket"]
        try:
            for turn in range(rng.randrange(20, 160)):
                if time.time() > until: break
                x = rng.random()
                if x < .22 and len(stack) < 16: last = push()
                elif x < .23 and len(stack) < 16: # many at once, with nothing or little between them
                    while len(stack) < 16: last = push()
                    r = vm("savepoint"); assert not r["ok"], where(); n["refused"] += 1
                elif x < .36 and stack: t, m = stack.pop(); r = vm.ok("rollback", ticket=t); assert (r["ticket"], r["savepoint_depth"]) == (t, len(stack)); n["rollbacks"] += 1; log.append(("back", len(stack))); check(vm, m)
                elif x < .44 and stack: t, _ = stack.pop(); r = vm.ok("release", ticket=t); assert (r["ticket"], r["savepoint_depth"]) == (t, len(stack)); n["releases"] += 1; log.append(("keep", len(stack)))
                elif x < .5:
                    ops = [("rollback", {"ticket": last + 1}), ("release", {"ticket": last + 9}), ("release", {})] + [(o, {"ticket": t}) for t, _ in stack[:-1] for o in ("rollback", "release")] + ([(o, {}) for o in ("mark", "rewind", "unmark")] if stack else [])
                    o, kw = rng.choice(ops); assert not vm(o, **kw)["ok"], (o, kw, where()); n["refused"] += 1; assert vm.ok("info")["savepoint_depth"] == len(stack), where()
                elif x < .54 and not stack:
                    if marked and rng.random() < .6: vm.ok("rewind"); m = copy.deepcopy(marked); n["rewinds"] += 1; log.append("rewind")
                    elif marked: vm.ok("unmark"); marked = None
                    else: vm.ok("mark"); marked = copy.deepcopy(m); n["marks"] += 1
                elif x < .57:
                    name = f"sstress-{os.getpid()}-{seed}-{turn}"; vm.ok("snapshot", name=name)
                    try:
                        b, bm = VM(image, "--from", name), copy.deepcopy(m); n["branches"] += 1; assert b.ok("info")["savepoint_depth"] == 0; t = b.ok("savepoint")["ticket"]; old = copy.deepcopy(bm)
                        for _ in range(rng.randrange(1, 8)): step(b, bm)
                        b.ok("rollback", ticket=t); check(b, old); b.close()
                        if not stack and rng.random() < .3: step(vm, copy.deepcopy(m)); vm.ok("restore", name=name); n["restores"] += 1; check(vm, m)
                    finally: vm.ok("delete", name=name)
                else: step(vm, m)
            if stack and rng.random() < .4: [vm.send("rollback", ticket=t) for t, _ in reversed(stack)]; time.sleep(rng.random() * .002 * len(stack)); vm.close(kill=True); n["killed"] += 1
            else:
                while stack: t, m = stack.pop(); vm.ok("rollback", ticket=t); n["rollbacks"] += 1; check(vm, m)
                if not m.tty: drain(vm, m)
                vm.close()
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
