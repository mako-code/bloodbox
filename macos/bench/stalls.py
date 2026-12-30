#!/usr/bin/env python3
"""How often checkpoint operations stall while 8 VMs write files, one build at a time, alternating.
Usage: python3 -I bench/stalls.py OLD_BINARY NEW_BINARY [OUT.json]
macOS sometimes blocks a write to a file for 0.1 to 4 s shortly after that file was cloned."""
import collections, concurrent.futures as cf, json, pathlib, random, subprocess, sys, time
def worker(bb, seed, secs):
    rng = random.Random(seed); p = subprocess.Popen([bb, "serve", "--checkpoints", "--snapshot", "ubuntu"], stdin=-1, stdout=-1); V = collections.defaultdict(list)
    def c(op, **k):
        t = time.perf_counter(); p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); p.stdin.flush(); r = json.loads(p.stdout.readline()); assert r["ok"], r; V[op].append((time.perf_counter() - t) * 1e3); return r
    c("write", path="f", content="old"); end = time.time() + secs
    while time.time() < end:
        time.sleep(rng.choice([0, .02, .1, .25, .5])); c("mark")
        if rng.random() < .5: c("exec", cmd="dd if=/dev/zero of=/tmp/w bs=1048576 count=32 2>/dev/null")
        time.sleep(rng.choice([0, 0, .05, .2])); c("write", path="f", content="new"); c("rewind"); assert c("read", path="f")["content"] == "old"; c("unmark")
    p.stdin.close(); p.wait(); return V
out = {}
for rnd in range(3):
    for k, bb in (("old", sys.argv[1]), ("new", sys.argv[2])):
        with cf.ThreadPoolExecutor(8) as ex:
            for V in ex.map(lambda i: worker(bb, rnd * 8 + i, 14), range(8)):
                for op, v in V.items(): out.setdefault(k, {}).setdefault(op, []).extend(v)
r = {k: {op: {"n": len(v), "p50": round(sorted(v)[len(v) // 2], 2), "over_200_ms": sum(x > 200 for x in v), "max": round(max(v))} for op, v in d.items() if op in ("mark", "rewind", "unmark")} for k, d in out.items()}
print(json.dumps(r, indent=1))
if len(sys.argv) > 3: pathlib.Path(sys.argv[3]).write_text(json.dumps(r, indent=1) + "\n")
