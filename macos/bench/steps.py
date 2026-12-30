#!/usr/bin/env python3
"""Mixed file and command steps: as single requests, pipelined, and as one run_steps group. Every output is checked.
Usage: python3 -I bench/steps.py [OUT.json] [NAME=BINARY ...]    (default: this build; the last one is also asked for run_steps)
The methods take turns in random order. Each has a long-lived VM of its own, because a rollback point changes what the next group finds in memory."""
import json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent; now = time.perf_counter
write = lambda path, data: ({"op": "write", "path": path, "data": data}, "")
read = lambda path, want: ({"op": "read", "path": path}, want)
run = lambda cmd, want: ({"op": "exec", "cmd": cmd}, want)
PRICES = "".join(f"item-{i} {i * 5}\n" for i in range(1, 41))
BUGGY = "#!/bin/sh\n# adds up the second column\nawk '{ sum += $1 } END { print sum + 0 }' \"$1\"\n"; FIXED = BUGGY.replace("$1 }", "$2 }")
def alternating(n): return lambda i: [x for k in range(n // 2) for x in (write(f"notes/{k % 8}.txt", f"round {i}, note {k}: remember the milk\n"), read(f"notes/{k % 8}.txt", f"round {i}, note {k}: remember the milk\n"))]
WORK = {
    "8 steps: write and read": alternating(8), "64 steps: write and read": alternating(64),
    "6 steps: repair a script": lambda i: [write("sum.sh", BUGGY), read("prices.txt", PRICES), run("sh sum.sh prices.txt", "0\n"), write("sum.sh", FIXED), read("sum.sh", FIXED), run("sh sum.sh prices.txt", "4100\n")],
    "12 steps: look around, change, test": lambda i: [*[read(f"src/{k}.sh", f"value{k}() {{ echo {k}; }}\n") for k in range(8)], write("test.sh", f"for f in src/*.sh; do . ./$f; done; echo $(($(value3) + $(value4) + {i}))\n"), run("grep -l 'echo 7' src/*.sh", "src/7.sh\n"), run("sh test.sh", f"{7 + i}\n"), read("test.sh", f"for f in src/*.sh; do . ./$f; done; echo $(($(value3) + $(value4) + {i}))\n")],
    "1 step: a command": lambda i: [run("echo ok", "ok\n")],
}


class Serve:
    def __init__(self, bb, *o):
        self.p = subprocess.Popen([bb, "serve", *o], stdin=-1, stdout=-1); self.send({"op": "write", "path": "prices.txt", "content": PRICES}, *({"op": "write", "path": f"src/{k}.sh", "content": f"value{k}() {{ echo {k}; }}\n"} for k in range(8)))
        for _ in range(9): assert self.recv()["ok"]
    def send(self, *rs): self.p.stdin.write(b"".join(json.dumps(r).encode() + b"\n" for r in rs)); self.p.stdin.flush()
    def recv(self): return json.loads(self.p.stdout.readline())
    def close(self): self.p.stdin.close(); self.p.wait()


def text(r): assert r["ok"], r; return r.get("content", r.get("stdout", ""))
def one_by_one(s, steps):
    out = []
    for x in steps: s.send(x); out.append(text(s.recv()))
    return out
def pipelined(s, steps): s.send(*steps); return [text(s.recv()) for _ in steps]
def marked(s, steps): s.send({"op": "mark"}); text(s.recv()); out = one_by_one(s, steps); s.send({"op": "unmark"}); text(s.recv()); return out
def group(atomic):
    def f(s, steps): s.send({"op": "run_steps", "steps": steps, "atomic": atomic}); r = s.recv(); assert r["ok"] and not r["rolled_back"], r; return [x["stdout"] for x in r["results"]]
    return f
METHODS = {"one request each": one_by_one, "pipelined": pipelined, "run_steps, atomic false": group(False), "mark, one request each, unmark": marked, "run_steps, atomic": group(True)}
def dist(v): s = sorted(v); return {f"p{q}": round(s[int((len(s) - 1) * q / 100)], 3) for q in (50, 95, 99)}


def main():
    builds = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a) or {"this": str(TOP / "build/bloodbox")}; out = next((a for a in sys.argv[1:] if "=" not in a), None); last = list(builds)[-1]; random.seed(5)
    R = {"date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1), "unit": "ms for all steps together", "versions": {k: subprocess.run([b, "--version"], capture_output=True, text=True).stdout.strip() for k, b in builds.items()}}
    for image, cpus in (("alpine", 1), ("ubuntu", 1), ("ubuntu", 4)):
        S = {(k, m): Serve(b, "--cpus", str(cpus), *["--checkpoints"] * (m == "mark, one request each, unmark"), image) for k, b in builds.items() for m in METHODS if k == last or m in ("one request each", "pipelined")}
        for work, make in WORK.items():
            T = {}
            for r in range(260):
                steps, want = map(list, zip(*make(r)))
                for k, m in random.sample(list(S), len(S)):
                    t = now(); got = METHODS[m](S[k, m], steps); dt = (now() - t) * 1e3; assert got == want, (k, m, got, want)
                    if r >= 10: T.setdefault(m if k == last else f"{k}: {m}", []).append(dt)
            R[f"{image}, {cpus} vCPU | {work}"] = {k: dist(T[k]) for k in sorted(T, key=list(METHODS).index if len(builds) == 1 else str)}
        for s in S.values(): s.close()
    if out: pathlib.Path(out).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in R.items()) + "\n}\n")
    for k, v in R.items():
        if "|" in k: print(k, "|", "; ".join(f"{m} {d['p50']} / {d['p95']}" for m, d in v.items()))


main()
