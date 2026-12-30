#!/usr/bin/env python3
"""Single exec with and without capture: python3 -I bench/exec_capture.py OUT.json OLD_BINARY NEW_BINARY

Latency: every row is a VM of its own, started from the image's snapshot. The rows take turns in random order, 40 requests at a time, so that a
busy moment of the computer hits all of them. Large output: one command writes 64 MiB, of which 16 KiB or 1 MiB are kept.
Footprint: phys_footprint of the VM process, new VMs that all run the same requests."""
import json, random, statistics, subprocess, sys, time

OUT, OLD, NEW = sys.argv[1:]
ROWS = {"old": (OLD, {}), "new": (NEW, {}), "new head": (NEW, {"capture": "head"}), "new tail": (NEW, {"capture": "tail"}), "new head_tail": (NEW, {"capture": "head_tail"})}
SMALL = {"shell builtin": {"cmd": "printf ready"}, "cat with stdin": {"argv": ["cat"], "stdin": "x" * 100}, "20 KB of output": {"cmd": "printf %020000d 0"}}


class VM:
    def __init__(self, binary, image):
        self.p = subprocess.Popen([binary, "serve", "--snapshot", image], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __call__(self, **request):
        line = json.dumps(request).encode() + b"\n"
        t = time.perf_counter_ns()
        self.p.stdin.write(line); self.p.stdin.flush()
        reply = self.p.stdout.readline()
        return (time.perf_counter_ns() - t) / 1000, json.loads(reply)

    def close(self):
        self.p.stdin.close(); self.p.wait(20)


def summary(us):
    us = sorted(us)
    return {"n": len(us), **{f"p{q}": round(us[min(len(us) - 1, len(us) * q // 100)], 1) for q in (50, 95, 99)}}


result = {"unit": "microseconds unless named otherwise"}
rng = random.Random(1)
for image in ("alpine", "ubuntu"):
    for name, request in SMALL.items():
        vms = {row: VM(b, image) for row, (b, _) in ROWS.items()}
        times = {row: [] for row in ROWS}
        for turn in range(51):
            for row in rng.sample(list(ROWS), len(ROWS)):
                got = [vms[row](op="exec", limit=16384, **request, **ROWS[row][1]) for _ in range(40)]
                assert all(r["ok"] and r["code"] == 0 for _, r in got), got[0]
                if turn: times[row] += [t for t, _ in got]
        for vm in vms.values(): vm.close()
        result[f"{image} | {name}"] = {row: summary(t) for row, t in times.items()}
    for limit in (16384, 1 << 20):
        vms = {row: VM(b, image) for row, (b, _) in ROWS.items()}
        times = {row: [] for row in ROWS}
        for turn in range(9):
            for row in rng.sample(list(ROWS), len(ROWS)):
                t, r = vms[row](op="exec", cmd="head -c 67108864 /dev/zero", limit=limit, base64=True, **ROWS[row][1])
                assert r["stdout_truncated"] and r["code"] == 0, r["code"]
                if turn: times[row].append(t)
        for vm in vms.values(): vm.close()
        result[f"{image} | 64 MiB written, {limit >> 10} KiB kept"] = {row: {"n": 8, "ms": round(statistics.median(t) / 1000, 1), "gib_per_s": round(1e6 / 16 / statistics.median(t), 2)} for row, t in times.items()}
    mib = {row: [] for row in ROWS}
    for turn in range(8):
        for row in rng.sample(list(ROWS), len(ROWS)):
            binary, extra = ROWS[row]
            vm = VM(binary, image)
            for _ in range(200): vm(op="exec", cmd="printf ready", limit=16384, **extra)
            for _ in range(5): vm(op="exec", cmd="head -c 4000000 /dev/zero", limit=1 << 20, **extra)
            mib[row].append(vm(op="info")[1]["host_footprint_bytes"] / 2**20); vm.close()
    result[f"{image} | process footprint after 205 commands"] = {row: {"n": 8, "mib": round(statistics.median(m), 1), "min": round(min(m), 1), "max": round(max(m), 1)} for row, m in mib.items()}
json.dump(result, open(OUT, "w"), indent=1)
for name, rows in result.items():
    if isinstance(rows, dict): print(name, {row: tuple(v.values())[1:] for row, v in rows.items()})
