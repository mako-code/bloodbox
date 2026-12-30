#!/usr/bin/env python3
"""Random cells against a model of what they must do: python3 -I bench/cells_stress.py [SECONDS] [OUT.json]
One VM after another for each image with 1 and 4 vCPUs, all at the same time. The model knows the variable of the interpreter, whether it runs, its background
jobs, a file, and the unread output of a live process that has nothing to do with it. Every reply is compared, and between steps the real processes are counted.
Some VMs are killed in the middle of a cell and have to leave nothing on the host."""
import collections, concurrent.futures as cf, copy, json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
IMAGES = [i for i in ("alpine", "ubuntu", "python", "node") if (TOP / f"build/images/{i}.img").exists()]
LANG = {"alpine": "shell", "ubuntu": "shell", "python": "python", "node": "javascript"}
P = {
    "shell": dict(say='printf %s "${{v-none}}"', put="v={}", file="printf {} > f", job="sleep 1000 &", fail="return {}", syntax="if", nap="sleep 77", die="exit {}", all="kill -9 $$"),
    "python": dict(say="print(globals().get('v', 'none'), end='')", put="v = {}", file="open('f', 'w').write('{}') and None", job="import subprocess; jobs = globals().get('jobs', []) + [subprocess.Popen(['sleep', '1000'])]", fail="raise SystemExit({})", syntax="x = (", nap="import time; time.sleep(77)", die="import os; os._exit({})", all="import os; os.kill(os.getpid(), 9)"),
    "javascript": dict(say="process.stdout.write(String(globalThis.v ?? 'none'));", put="globalThis.v = {};", file="require('fs').writeFileSync('f', '{}');", job="require('child_process').spawn('sleep', ['1000']); 0;", fail="throw {}", syntax="x = (", nap="new Promise(r => setTimeout(r, 77000))", die="process.exit({})", all="process.kill(process.pid, 'SIGKILL'); for (;;);"),
}


class Model:
    def __init__(self): self.v, self.on, self.jobs, self.f, self.pipe = "none", "", 0, "start", b"" # on: "", "yes", or "dead" when it was killed between two cells
    def end(self): self.v, self.on, self.jobs = "none", "", 0


def cell(m, lang, rng):
    """A random cell: its source and what it has to do to the model. Returns the request and the expected code, stdout and running."""
    p, forked = P[lang], lang != "javascript" and rng.random() < .3; kind = rng.choice(("say", "say", "put", "put", "file", "job", "fail", "syntax", "nap", "die", "all")); n = rng.randrange(1, 99); real = m; code = 0
    if kind == "nap" and rng.random() < .7: kind = "put"
    if kind == "job" and m.jobs > 4: kind = "say"
    src = (p["say"].format() + "\n" if kind != "say" else "") + p[kind].format(n); req = {"op": lang, "source": src} | ({"forked": True} if forked else {})
    if m.on == "dead": m.end(); return req, (125, "", False)
    m.on = "yes"; out = m.v; m = copy.copy(m) if forked else m
    if kind == "put": m.v = str(n)
    if kind == "file": real.f = str(n)
    if kind == "job": m.jobs += 1
    if kind == "syntax": code, out = (2, out) if lang == "shell" else (1, "") # a shell reads line by line
    if kind == "fail": code = n if lang != "javascript" else 1
    if kind in ("die", "all"): code = n if kind == "die" else 137
    if kind == "nap": code = 124; real.end()
    elif kind in ("die", "all") and forked and (lang, kind) != ("shell", "all"): pass
    elif kind in ("die", "all"): real.end()
    return req, (code, out, bool(real.on))


class VM:
    def __init__(self, image, cpus, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *(o or ("--cpus", str(cpus))), image], stdin=-1, stdout=-1)
    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def __call__(self, op, **kw): self.send(op, **kw); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, kw, r); return r
    def close(self, kill=False):
        if kill: self.p.kill()
        self.p.stdin.close(); code = self.p.wait(30); self.p.stdout.close(); assert kill or code == 0


def life(image, cpus, seed, until):
    rng, n, lang = random.Random(seed), collections.Counter(), LANG[image]
    LATE = {"timeout_ms": 700}
    while time.time() < until:
        vm, m, marks = VM(image, cpus), Model(), {}; n["vms"] += 1; vm.ok("write", path="f", content="start"); vm.ok("process_start", process=1, cmd="exec cat"); log = []
        def check(r, want, kind="cell"): got = (r["code"], r["stdout"], r["running"]); assert got == want, (image, cpus, seed, kind, got, want, r, log[-8:]); n["cells"] += 1; n["timed_out"] += want[0] == 124
        for turn in range(rng.randrange(20, 120)):
            if time.time() > until: break
            k = rng.random()
            if k < .45: req, want = cell(m, lang, rng); log.append(req); check(vm.ok(**req, **LATE), want); n["forked"] += "forked" in req
            elif k < .60: # a group: undone as a whole if anything in it fails
                new = copy.deepcopy(m); steps, wants = [], []
                for _ in range(rng.randrange(1, 7)):
                    j = rng.random()
                    if j < .7: req, want = cell(new, lang, rng)
                    elif j < .8: req, want = {"op": "cell_close"}, (0, "", False); new.end()
                    elif j < .9: req, want = {"op": "read", "path": "f"}, (0, new.f, None)
                    else: req, want = {"op": "write", "path": "f", "data": "group"}, (0, "", None); new.f = "group"
                    steps.append(req); wants.append(want)
                    if want[0]: break
                atomic, dry = rng.random() < .7, rng.random() < .2; log.append(steps); r = vm("run_steps", steps=steps, atomic=atomic or dry, dry_run=dry, **LATE); undo = (atomic or dry) and (dry or bool(wants[-1][0]))
                assert [(x["code"], x["stdout"], x.get("running")) for x in r["results"]] == wants and r["rolled_back"] == undo, (image, cpus, seed, wants, str(r)[:1500], log[-5:]); n["groups"] += 1; n["group_steps"] += len(wants); n["rolled_back"] += undo
                if not undo: m = new
            elif k < .70: # a trial, of a mark or of now
                mark = "mark" in marks and rng.random() < .5; back = copy.deepcopy(marks["mark"] if mark else m); req, want = cell(m, lang, rng); req.pop("forked", 0); log.append(("trial", req))
                m = copy.deepcopy(back)
                r = vm("trial", language=lang, source=req["source"], to_mark=mark, **LATE); assert r["ok"] and "rewind_us" in r, r; n["trials"] += 1
            elif k < .75: log.append("close"); assert vm.ok("cell_close")["running"] is False; m.end()
            elif k < .79: # everything of the user dies: the interpreter, its jobs and the live process
                log.append("kill"); vm.ok("exec", cmd="kill -9 -1"); vm.ok("process_close", process=1); vm.ok("process_start", process=1, cmd="exec cat"); m.pipe = b""
                if m.on: m.v, m.on, m.jobs = "none", "dead", 0
            elif k < .83 and m.on == "yes": r = vm("python" if lang != "python" else "shell", source="1"); assert not r["ok"] and r["running"], r; n["refused"] += 1
            elif k < .90:
                name = rng.choice(("mark", "a")); log.append(("mark", name))
                if name in marks: vm.ok("rewind", name=name) if rng.random() < .8 else (vm.ok("unmark", name=name), marks.pop(name)); m = copy.deepcopy(marks[name]) if name in marks else m; n["rewinds"] += name in marks
                else: vm.ok("mark", name=name); marks[name] = copy.deepcopy(m)
            elif k < .92: # goes on as a branch of a named snapshot
                name = f"cs-{os.getpid()}-{seed}-{n['snapshots']}"; n["snapshots"] += 1; log.append("branch"); vm.ok("snapshot", name=name); new = VM(image, cpus, "--from", name); new.ok("ping"); vm.ok("delete", name=name); vm.close(rng.random() < .5); vm, marks = new, {}
            else: data = rng.randbytes(9).hex(); vm.ok("process_io", process=1, stdin=data, max_bytes=0); m.pipe += data.encode(); time.sleep(0)
            r = vm.ok("exec", cmd="cat f; echo; for p in $(grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null); do grep -q 1000 ${p%comm}cmdline 2>/dev/null && echo job; done; true")["stdout"].split("\n"); assert (r[0], r.count("job")) == (m.f, m.jobs), (image, cpus, seed, r, vars(m), log[-8:]); n["checks"] += 1
            if rng.random() < .2:
                got = b""
                while len(got) < len(m.pipe): got += vm.ok("process_io", process=1, wait_ms=3000)["stdout"].encode()
                assert got == m.pipe, (got, m.pipe, log[-8:]); m.pipe = b""
        kill = rng.random() < .3; n["killed"] += kill
        if kill: vm.send(lang, source=P[lang]["job"] + "\n" + P[lang]["nap"]); time.sleep(rng.random() * .02)
        vm.close(kill)
    return n


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 45; before = set(os.listdir(TOP / "build/tmp")); until, seed = time.time() + secs, random.randrange(1 << 32); jobs = [(i, c) for i in IMAGES for c in (1, 4)]
    with cf.ThreadPoolExecutor(len(jobs)) as ex: total = sum(ex.map(lambda x: life(*x[1], seed + x[0], until), enumerate(jobs)), collections.Counter())
    subprocess.run([BB, "serve", "--checkpoints", "alpine"], stdin=subprocess.DEVNULL, check=True) # sweeps up after killed ones
    left = sorted(set(os.listdir(TOP / "build/tmp")) - before)
    out = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "seconds": secs, "seed": seed, "vms_at_a_time": f"{', '.join(IMAGES)}, each with 1 and 4 vCPU", **total, "differences": 0, "files_left": left}
    print(json.dumps(out)); assert not left
    if len(sys.argv) > 2: pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=1) + "\n")


main()
