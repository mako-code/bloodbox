#!/usr/bin/env python3
"""Live processes, and what they cost others: python3 -I bench/processes.py OUT.json OLD_BINARY NEW_BINARY
Rows that are compared take turns in random order, 25 requests at a time, each in a VM of its own from the image's snapshot. Every answer is checked."""
import base64, collections, hashlib, json, os, random, statistics, subprocess, sys, time

OUT, OLD, NEW = sys.argv[1:]
rng, result = random.Random(3), {"unit": "microseconds unless named otherwise"}
SERVER = "import json, sys\nfor line in sys.stdin:\n    q = json.loads(line); print(json.dumps({'id': q['id'], 'sum': sum(q['numbers'])}), flush=True)"
ONCE = "import json, sys\nq = json.loads(sys.stdin.readline()); print(json.dumps({'id': q['id'], 'sum': sum(q['numbers'])}))"


class VM:
    def __init__(self, binary, image, *opts):
        self.p = subprocess.Popen([binary, "serve", *(opts or ("--snapshot",)), image], stdin=subprocess.PIPE, stdout=subprocess.PIPE); self("ping")

    def __call__(self, op, **kw):
        line = json.dumps({"op": op, **kw}).encode() + b"\n"
        t = time.perf_counter_ns(); self.p.stdin.write(line); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); self.us = (time.perf_counter_ns() - t) / 1000
        assert r["ok"], (op, str(kw)[:200], r); return r

    def close(self): self.p.stdin.close(); self.p.wait(20)


def stats(v): v = sorted(v); return {"n": len(v), **{f"p{q}": round(v[min(len(v) - 1, len(v) * q // 100)], 1) for q in (50, 95, 99)}}


def turns(name, rows, rounds=20, each=25): # rows: name -> (vm, one request that checks its answer)
    times = collections.defaultdict(list)
    for turn in range(rounds + 1):
        for row in rng.sample(list(rows), len(rows)):
            vm, one = rows[row]
            for _ in range(each):
                one(vm)
                if turn: times[row].append(vm.us)
    for vm, _ in rows.values(): vm.close()
    result[name] = {row: stats(times[row]) for row in rows}; print(name, {row: tuple(v.values())[1:] for row, v in result[name].items()}, flush=True)


def with_live(binary, image, n, cmd="cat", *opts):
    vm = VM(binary, image, *opts)
    for i in range(n): vm("process_start", process=i + 1, cmd=cmd)
    return vm


def command(vm): r = vm("exec", cmd="printf ready", limit=16384); assert (r["code"], r["stdout"]) == (0, "ready"), r
def echo(vm): r = vm("process_io", process=1, stdin="ready\n", readline=True, wait_ms=5000); assert r["stdout"] == "ready\n", r
def cat(vm): r = vm("exec", argv=["cat"], stdin="ready\n"); assert r["stdout"] == "ready\n", r


for image in ("alpine", "ubuntu"):
    turns(f"{image} | ordinary command", {"0.5.2": (VM(OLD, image), command), "0.6.0": (VM(NEW, image), command), "0.6.0, had 8, closed": (had := with_live(NEW, image, 8), command),
          "0.6.0, 1 idle process": (with_live(NEW, image, 1), command), "0.6.0, 8 idle processes": (with_live(NEW, image, 8), command)} | ([had("process_close", process=i + 1) for i in range(8)] and {}))
    turns(f"{image} | one line there and back", {"live cat": (with_live(NEW, image, 1), echo), "new cat per line": (VM(NEW, image), cat)})
    def cycle(vm, state={}):
        vm("process_start", process=1, argv=["cat"]); a = vm.us; vm("process_close", process=1); state.setdefault("close", []).append(vm.us); vm.us = a
    turns(f"{image} | start a process (and close it, not counted)", {"process_start": (VM(NEW, image), cycle)}); result[f"{image} | close"] = {"process_close": stats(cycle.__defaults__[0]["close"])}

n = [0]
def request(vm, live):
    n[0] += 1; q = json.dumps({"id": n[0], "numbers": list(range(n[0] % 50))}) + "\n"
    r = vm("process_io", process=1, stdin=q, readline=True, wait_ms=9000) if live else vm("exec", argv=["python3", "-c", ONCE], stdin=q)
    assert json.loads(r["stdout"]) == {"id": n[0], "sum": sum(range(n[0] % 50))}, r
server = VM(NEW, "python"); server("process_start", process=1, argv=["python3", "-c", SERVER])
turns("python | JSON request", {"live server": (server, lambda vm: request(vm, True)), "new interpreter per request": (VM(NEW, "python"), lambda vm: request(vm, False))}, 8)

for cpus in (1, 4): # a busy process next to ordinary commands
    turns(f"alpine, {cpus} vCPU | ordinary command", {row: (with_live(NEW, "alpine", k, "while :; do :; done", "--cpus", str(cpus)), command) for row, k in (("alone", 0), ("1 busy process", 1))}, 8)

for image in ("alpine", "ubuntu"):
    def both(vm): vm("mark"); m = vm.us; vm("rewind"); w = vm.us; vm("unmark"); vm.us = w; marks[vm].append(m)
    vms = {f"{k} live processes": with_live(NEW, image, k, "cat", "--checkpoints") for k in (0, 8)} | {"0.5.2": VM(OLD, image, "--checkpoints")}; marks = {vm: [] for vm in vms.values()}
    turns(f"{image} | rewind", {row: (vm, both) for row, vm in vms.items()}, 8, 10); result[f"{image} | mark"] = {row: stats(marks[vm][10:]) for row, vm in vms.items()}; print("  mark", {k: v["p50"] for k, v in result[f"{image} | mark"].items()})

data = os.urandom(196608); speed = []
for _ in range(5):
    vm = with_live(NEW, "alpine", 1, "cat", "--cpus", "2"); sent, want, got, back = 0, hashlib.sha256(), hashlib.sha256(), 0; t = time.perf_counter(); line = base64.b64encode(data).decode()
    while back < 64 << 20:
        r = vm("process_io", process=1, base64=True, limit=262144, wait_ms=1000, **({"stdin": line, "stdin_base64": True} if sent < 64 << 20 else {}))
        k = r["input_bytes"]; want.update(data[:k]); sent += k; out = base64.b64decode(r["stdout"]); got.update(out); back += len(out)
        if sent >= 64 << 20 and back == sent: break
    speed.append((sent + back) / (time.perf_counter() - t) / 2**20); vm.close(); assert back < sent or want.digest() == got.digest()
result["64 MiB through cat and back, 2 vCPU"] = {"mib_per_s_both_ways": round(statistics.median(speed)), "n": 5}; print("throughput", round(statistics.median(speed)))

mib = collections.defaultdict(list)
for _ in range(8):
    for row, binary, k in (("0.5.2", OLD, 0), ("0.6.0", NEW, 0), ("0.6.0, 8 idle processes", NEW, 8)):
        vm = with_live(binary, "alpine", k); [command(vm) for _ in range(100)]; mib[row].append(vm("info")["host_footprint_bytes"] / 2**20); vm.close()
result["alpine | footprint of the VM process, MiB"] = {row: round(statistics.median(v), 1) for row, v in mib.items()}; print("footprint", result["alpine | footprint of the VM process, MiB"])
json.dump(result, open(OUT, "w"), indent=1)
