#!/usr/bin/env python3
"""Cells in a resident interpreter against a fresh process for each. Every output is checked.
Usage: python3 -I bench/cells.py [OUT.json]
Methods take turns in random order in one VM, except where a VM has to start. Trials have rounds of their own: whatever comes after a rewind has to map its memory again. "data" is what an agent does with a loaded file: import json, read 2000 records, answer a question. A
fresh process has to load them each time, a resident interpreter once."""
import json, os, pathlib, random, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent; BB = str(TOP / "build/bloodbox"); now = time.perf_counter
LANG = {"alpine": "shell", "ubuntu": "shell", "python": "python", "node": "javascript"}
ROWS = [{"id": i, "name": f"item-{i}", "n": i * 7 % 100} for i in range(2000)]; WANT = sum(r["n"] for r in ROWS if r["id"] % 3 == 0)
ONE = {"shell": 'printf %s "$((20 + 1))"', "python": "print(20 + 1, end='')", "javascript": "process.stdout.write(String(20 + 1))"}
LOAD = {"shell": "while IFS=, read -r i n; do eval \"n_$i=$n\"; done < rows.csv", "python": "import json\nrows = json.load(open('rows.json'))", "javascript": "globalThis.rows = JSON.parse(require('fs').readFileSync('rows.json')); 0"}
ASK = {"shell": "s=0 i=0; while [ $i -lt 2000 ]; do eval \"s=\\$((s + n_$i))\"; i=$((i + 3)); done; printf %s $s", "python": "print(sum(r['n'] for r in rows if r['id'] % 3 == 0), end='')", "javascript": "process.stdout.write(String(rows.filter(r => r.id % 3 == 0).reduce((a, r) => a + r.n, 0)))"}
RUN = {"shell": ["sh", "-c"], "python": ["python3", "-c"], "javascript": ["node", "-e"]}


class VM:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def send(self, *rs): self.p.stdin.write(b"".join(json.dumps(r).encode() + b"\n" for r in rs)); self.p.stdin.flush()
    def __call__(self, op, **kw): self.send({"op": op, **kw}); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def close(self): self.p.stdin.close(); self.p.wait()


def dist(v): s = sorted(v); return {**{f"p{q}": round(s[int((len(s) - 1) * q / 100)], 3) for q in (50, 95)}, "n": len(v)}


def measure(image, cpus):
    L, R = LANG[image], {}; vm = VM(image, "--cpus", str(cpus))
    def add(k, t): R.setdefault(k, []).append(t * 1e3)
    def turns(rounds, ways):
        for i in range(rounds + 2):
            for k in random.sample(list(ways), len(ways)):
                t = now(); got = ways[k](); t = now() - t; assert got in (None, "21", str(WANT)), (k, got)
                if i > 1: add(k, t)
    fresh = lambda src: vm("exec", argv=[*RUN[L], src])["stdout"]; cell = lambda src, **kw: vm(L, source=src, **kw)["stdout"]; trial = lambda **kw: vm("trial", **kw)["stdout"]
    def group(steps): r = vm("run_steps", steps=steps, atomic=False)["results"]; assert all(x["stdout"] == "21" for x in r) and len(r) == 10
    vm("write", path="rows.json", content=json.dumps(ROWS)); vm("write", path="rows.csv", content="".join(f"{r['id']},{r['n']}\n" for r in ROWS)); few = 200 if L == "shell" else 25; fork = L != "javascript"
    def start(): vm("cell_close"); t = now(); out = cell(ONE[L]); add("start: first cell of a new interpreter", now() - t); return out
    turns(few, {"(restart)": start}); R.pop("(restart)")
    turns(few, {"small: fresh process": lambda: fresh(ONE[L]), "small: cell": lambda: cell(ONE[L]), **({"small: forked cell": lambda: cell(ONE[L], forked=True)} if fork else {})})
    turns(200, {"small: cell": lambda: cell(ONE[L])})
    turns(10 if L != "shell" else 60, {"ten small: fresh processes in one run_steps": lambda: group([{"op": "exec", "argv": [*RUN[L], ONE[L]]}] * 10), "ten small: cells in one run_steps": lambda: group([{"op": L, "source": ONE[L]}] * 10)})
    t = now(); cell(LOAD[L]); add("data: load it once, in a cell", now() - t)
    turns(25, {"data: fresh process, loads and answers": lambda: fresh(LOAD[L] + "\n" + ASK[L]), "data: cell": lambda: cell(ASK[L]), **({"data: forked cell": lambda: cell(ASK[L], forked=True)} if fork else {})})
    turns(25, {"data: trial of a fresh process": lambda: trial(language="exec", argv=[*RUN[L], LOAD[L] + "\n" + ASK[L]]), "data: trial of a cell": lambda: trial(language=L, source=ASK[L])})
    vm("mark"); turns(25, {"data: trial of a cell, to_mark": lambda: trial(language=L, source=ASK[L], to_mark=True)}); vm("unmark")
    # Branches of a VM whose interpreter has the data already, against branches that start and load one.
    name = f"bench-{os.getpid()}"; vm("snapshot", name=name)
    try:
        def branch(f): t = now(); b = VM(image, "--from", name); assert f(b)["stdout"] == str(WANT); t = now() - t; b.close(); return t
        for i in range(12):
            for k, f in random.sample([("branch: first answer of the interpreter in it", lambda b: b(L, source=ASK[L])), ("branch: first answer of a fresh process", lambda b: b("exec", argv=[*RUN[L], LOAD[L] + "\n" + ASK[L]]))], 2): t = branch(f); i and add(k, t)
    finally: vm("delete", name=name)
    out = {k: dist(v) for k, v in R.items()}; pid = {"shell": "echo $$", "python": "import os; print(os.getpid())", "javascript": "console.log(process.pid)"}[L]; vm("cell_close"); p = cell(pid).strip()
    out["guest memory of a new interpreter, KiB (VmRSS, and RssAnon of it)"] = [int(x) for x in vm("exec", cmd=f"cat /proc/{p}/status | grep -E '^VmRSS|^RssAnon' | tr -dc '0-9\\n'")["stdout"].split()]
    vm.close(); return out


def main():
    random.seed(9); R = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1), "unit": "ms, seen by the client"}
    for image in LANG:
        for cpus in (1, 4):
            if (TOP / f"build/images/{image}.img").exists(): R[f"{image}, {cpus} vCPU"] = measure(image, cpus)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: " + ("{\n" + ",\n".join(f"  {json.dumps(a)}: {json.dumps(b)}" for a, b in v.items()) + "\n }" if isinstance(v, dict) else json.dumps(v)) for k, v in R.items()) + "\n}\n")
    for k, v in R.items(): print(k, v if not isinstance(v, dict) else "\n" + "\n".join(f"  {a:62s} {b['p50']:9.3f} / {b['p95']:9.3f}" if isinstance(b, dict) else f"  {a} {b}" for a, b in v.items()))


main()
