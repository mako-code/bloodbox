#!/usr/bin/env python3
"""The same commands one request at a time, pipelined, and as one exec_many group. Every output is checked.
Usage: python3 -I bench/exec_many.py [OUT.json] [NAME=BINARY ...]    (default: this build; others are only asked for exec)
Methods alternate in random order within each round. Each has a long-lived VM of its own, since a rollback also gives the
guest memory whose pages the host has yet to touch."""
import json, os, pathlib, random, subprocess, sys, time
TOP = pathlib.Path(__file__).resolve().parent.parent; now = time.perf_counter
KINDS = {"shell builtin": lambda i: ({"cmd": f"printf %s {i}"}, str(i)), "external program": lambda i: ({"argv": ["cat"], "stdin": f"in{i}"}, f"in{i}"), "write and read a file": lambda i: ({"cmd": f"echo {i} > n; cat n"}, f"{i}\n")}
class Serve:
    def __init__(self, bb, *o): self.p = subprocess.Popen([bb, "serve", *o], stdin=-1, stdout=-1)
    def send(self, *rs): self.p.stdin.write(b"".join(json.dumps(r).encode() + b"\n" for r in rs)); self.p.stdin.flush()
    def recv(self): return json.loads(self.p.stdout.readline())
    def close(self): self.p.stdin.close(); self.p.wait()
def one_by_one(s, steps):
    out = []
    for x in steps: s.send({"op": "exec", **x}); out.append(s.recv()["stdout"])
    return out
def pipelined(s, steps):
    out = []
    for i in range(0, len(steps), 40): part = steps[i:i + 40]; s.send(*({"op": "exec", **x} for x in part)); out += [s.recv()["stdout"] for _ in part]
    return out
def group(**kw):
    def f(s, steps): s.send({"op": "exec_many", "commands": steps, **kw}); r = s.recv(); assert r["ok"] and r["rolled_back"] == kw.get("dry_run", False), r; return [x["stdout"] for x in r["results"]]
    return f
METHODS = {"one request each": one_by_one, "pipelined": pipelined, "exec_many": group(atomic=False), "exec_many, atomic": group(atomic=True), "exec_many, dry_run": group(dry_run=True)}
def dist(v): s = sorted(v); q = lambda p: round(s[int((len(s) - 1) * p)], 3); return {"p50": q(.5), "p95": q(.95), "p99": q(.99)}
def main():
    out = sys.argv[1] if len(sys.argv) > 1 and "=" not in sys.argv[1] else None; builds = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a) or {"this": str(TOP / "build/bloodbox")}; last = list(builds)[-1]; random.seed(3)
    R = {"date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1), "unit": "ms per group", "versions": {k: subprocess.run([b, "--version"], capture_output=True, text=True).stdout.strip() for k, b in builds.items()}}
    for image, o in (("alpine", ["--snapshot"]), ("ubuntu", ["--snapshot"]), ("ubuntu, 4 vCPU", ["--cpus", "4"])):
        S = {(k, m): Serve(b, *o, image.split(",")[0]) for k, b in builds.items() for m in METHODS if k == last or not m.startswith("exec_many")}
        for kind, make in KINDS.items():
            for n, rounds in ((1, 300), (5, 200), (20, 80), (128, 20)):
                steps, want = zip(*(make(i) for i in range(n))); T = {}
                todo = list(S)
                for r in range(rounds + 5):
                    for k, m in random.sample(todo, len(todo)):
                        t = now(); got = METHODS[m](S[k, m], list(steps)); dt = (now() - t) * 1e3; assert got == list(want), (k, m, got[:3])
                        if r >= 5: T.setdefault(m if k == last else f"{k}: {m}", []).append(dt)
                R[f"{image} | {kind} | {n}"] = {k: {**dist(v), "commands_per_s": round(n / dist(v)["p50"] * 1e3)} for k, v in T.items()}
        for s in S.values(): s.close()
    if out: pathlib.Path(out).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in R.items()) + "\n}\n")
    for k, v in R.items():
        if isinstance(v, dict) and "versions" != k: print(k, "|", "; ".join(f"{m} {d['p50']} ({d['commands_per_s']}/s)" for m, d in v.items()))
main()
