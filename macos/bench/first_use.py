#!/usr/bin/env python3
"""First use of a toolchain in a cold VM, two versions in turns: python3 -I bench/first_use.py OUT.json OLD_BINARY NEW_BINARY
From starting the VM process to the first checked answer, with the exits and the footprint of the VM process at that point."""
import json, pathlib, random, statistics, subprocess, sys, time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from developer_tasks import task

out, old, new = sys.argv[1:]
rows, rng, now = {}, random.Random(5), time.perf_counter
for turn in range(41):
    for name, binary in rng.sample([("old", old), ("new", new)], 2):
        for image in ("alpine", "ubuntu", "python", "node", "gcc"):
            command, want = ("printf ready", "ready") if image in ("alpine", "ubuntu") else task(image, turn).steps[0]
            t = now()
            p = subprocess.Popen([binary, "serve", image], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            def call(**k): p.stdin.write(json.dumps(k).encode() + b"\n"); p.stdin.flush(); return json.loads(p.stdout.readline())
            r = call(op="exec", cmd=command); ms = (now() - t) * 1e3
            assert (r["code"], r["stdout"], r["stderr"]) == (0, want, ""), r
            i = call(op="info"); p.stdin.close(); assert p.wait() == 0
            if turn: rows.setdefault(image, {}).setdefault(name, []).append((ms, i["vm_exits"], i["host_footprint_bytes"] / 2**20))
result = {i: {n: {"n": len(v), "ms_p50": round(statistics.median(x[0] for x in v), 1), "ms_p95": round(sorted(x[0] for x in v)[len(v) * 95 // 100], 1),
          "vm_exits": statistics.median(x[1] for x in v), "footprint_mib": round(statistics.median(x[2] for x in v), 1)} for n, v in r.items()} for i, r in rows.items()}
pathlib.Path(out).write_text(json.dumps(result, indent=1) + "\n")
for i, r in result.items(): print(i, {n: tuple(v.values())[1:] for n, v in r.items()})
