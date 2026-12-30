#!/usr/bin/env python3
"""Repeated rewinds and restores in one VM, large disk overlays, and disk throughput. Builds run alternately.
Usage: python3 -I bench/endurance.py CYCLES OUT.json NAME=BINARY [NAME=BINARY]      (each binary next to its own images)
Every cycle changes memory and disk, flushes, goes back and verifies the content of both."""
import json, os, pathlib, random, subprocess, sys, time
now = time.perf_counter
class Serve:
    def __init__(self, bb, image, *o): self.p = subprocess.Popen([bb, "serve", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **k):
        t = now(); self.p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); self.ms = (now() - t) * 1e3
        assert r["ok"] and not r.get("code"), (op, r); return r
    def t(self, op, **k): self(op, **k); return self.ms
    def close(self): self.p.stdin.close(); assert not self.p.wait()
def dist(v): s = sorted(v); q = lambda p: round(s[min(len(s) - 1, int(len(s) * p))], 2); return {"n": len(s), "p50": q(.5), "p95": q(.95), "p99": q(.99), "max": round(s[-1], 1), "over_200_ms": sum(x > 200 for x in s)}
def cycles(bb, image, opts, n, kind):
    """kind mark: mark, change, rewind, unmark. kind restore: change, restore a named snapshot."""
    s = Serve(bb, image, "--checkpoints", *opts); name = f"end{os.getpid()}"; T = {}; curve = []
    s("exec", cmd="head -c 3000000 /dev/urandom > keep; cp keep /tmp/keep; md5sum keep /tmp/keep > /tmp/sum; echo 0 > n; sync")
    if kind == "restore": s("snapshot", name=name)
    def size(i): r = s("info"); curve.append({"cycle": i, "footprint_mib": round(r["host_footprint_bytes"] / 2**20, 1), **({"disk_file_mib": round(r["disk_file_bytes"] / 2**20, 1), "disk_files": r["disk_files"]} if "disk_files" in r else {})})
    try:
        t0 = now()
        for i in range(n):
            if i in (0, 10, 100, 300) or i % 1000 == 0: size(i)
            rec = {}
            if kind == "mark": rec["mark"] = s.t("mark")
            rec["work"] = s.t("exec", cmd=f"head -c 1000000 /dev/urandom > new; dd if=new of=keep conv=notrunc bs=65536 2>/dev/null; echo {i} > n; echo x > /tmp/keep; sync")
            rec[kind if kind == "restore" else "rewind"] = s.t("restore", name=name) if kind == "restore" else s.t("rewind")
            rec["verify"] = s.t("exec", cmd="md5sum -c /tmp/sum >/dev/null && test ! -e new && test $(cat n) = 0")
            if kind == "mark": rec["unmark"] = s.t("unmark")
            for k, v in rec.items(): T.setdefault(k, []).append(v)
        dt = now() - t0; size(n)
    finally:
        if kind == "restore": subprocess.run([bb, "delete", image, name], capture_output=True)
    s.close(); return {"cycles_per_second": round(n / dt, 1), "ms": {k: dist(v) for k, v in T.items()}, "memory": curve}
def bare(bb, n):
    """One mark, n rewinds and nothing else: what does a rewind leave in the process?"""
    s = Serve(bb, "alpine", "--checkpoints", "--snapshot"); s("write", path="f", content="x"); s("mark"); T = []; curve = {}
    for i in range(n + 1):
        if i in (1, 100, 300) or i % (n // 12) == 0: curve[i] = round(s("info")["host_footprint_bytes"] / 2**20, 1)
        T.append(s.t("rewind"))
    assert s("read", path="f")["content"] == "x"; s.close(); return {"ms": {"rewind": dist(T)}, "footprint_mib_after": curve}
def groups(bb, n):
    """Atomic groups in one VM, half of them undone, with a check of the state after each."""
    s = Serve(bb, "ubuntu", "--snapshot"); T = {"kept": [], "undone": []}; curve = {}; value = "0"; s("write", path="f", content="0"); t0 = now()
    for i in range(1, n + 1):
        t = now(); s.p.stdin.write(json.dumps({"op": "exec_many", "commands": [{"cmd": f"printf {i} > f; head -c 300000 /dev/zero > b{i % 5}; sync"}, {"cmd": "cat f"}, {"cmd": f"exit {i % 2}"}]}).encode() + b"\n"); s.p.stdin.flush(); r = json.loads(s.p.stdout.readline())
        T["undone" if i % 2 else "kept"].append((now() - t) * 1e3); assert r["ok"] == (i % 2 == 0) == (not r["rolled_back"]) and r["results"][1]["stdout"] == str(i), r
        if i % 2 == 0: value = str(i)
        assert s("read", path="f")["content"] == value
        if i in (1, 100, 300) or i % (n // 6) == 0: x = s("info"); curve[i] = [round(x["host_footprint_bytes"] / 2**20, 1), round(x["disk_file_bytes"] / 2**20, 1)]
    dt = now() - t0; s.close(); return {"groups_per_second": round(n / dt, 1), "ms": {k: dist(v) for k, v in T.items()}, "footprint_and_disk_file_mib_after": curve}
def large(bb, rounds):
    """An overlay of 96 MiB: snapshot, keep writing at once in parent and branch, compare both with what they should hold."""
    T = {}; add = lambda k, v: T.setdefault(k, []).append(v); name = f"large{os.getpid()}"; s = Serve(bb, "ubuntu", "--checkpoints", "--mem", "512")
    s("exec", cmd="head -c 100663296 /dev/urandom > big; sync"); w = "for i in 1 2 3 4 5 6 7 8; do dd if=/dev/urandom of=big bs=4096 count=64 seek=$((i*2900)) conv=notrunc 2>/dev/null; sync; done; md5sum big > sum; sync"
    try:
        for _ in range(rounds):
            s("exec", cmd="md5sum big > sum; sync"); add("snapshot", s.t("snapshot", name=name)); add("8 flushed writes after it", s.t("exec", cmd=w)); s("trim"); s("exec", cmd="md5sum -c sum")
            t = now(); b = Serve(bb, "ubuntu", "--checkpoints", "--from", name); b("exec", cmd="true"); add("new branch to first result", (now() - t) * 1e3); add("8 flushed writes in a new branch", b.t("exec", cmd="md5sum -c sum && " + w)); b("trim"); b("exec", cmd="md5sum -c sum"); b.close()
            add("restore", s.t("restore", name=name)); s("trim"); s("exec", cmd="md5sum -c sum"); s("delete", name=name)
        r = s("info")
    finally: subprocess.run([bb, "delete", "ubuntu", name], capture_output=True)
    s.close(); return {"ms": {k: dist(v) for k, v in T.items()}, **{k: r[k] for k in ("disk_blocks_bytes", "disk_file_bytes", "disk_files") if k in r}}
def disk(bb):
    """MiB/s seen by the guest, through the caches of guest and host."""
    s = Serve(bb, "alpine", "--mem", "256"); R = {}; mib = lambda cmd, n: n / (s.t("exec", cmd=cmd) / 1e3)
    R["write 256 MiB, flushed"] = mib("dd if=/dev/zero of=a bs=1048576 count=256 2>/dev/null; sync", 256); s("trim"); R["read 256 MiB"] = mib("cat a > /dev/null", 256); s("trim")
    R["overwrite 256 MiB, flushed"] = mib("dd if=/dev/zero of=a bs=1048576 count=256 conv=notrunc 2>/dev/null; sync", 256)
    R["overwrite 2000 random 4 KiB blocks, flushed"] = mib("i=0; x=1; while [ $i -lt 2000 ]; do x=$(((x*1103515245+12345)%2147483648)); echo $((x%65000)); i=$((i+1)); done > o; while read s; do printf %4096s x; done < o | dd of=a bs=4096 seek=1000 conv=notrunc 2>/dev/null; sync", 7.8); s("trim")
    R["read again"] = mib("cat a > /dev/null", 256); s.close(); return R
def main():
    n = int(sys.argv[1]); B = dict(a.split("=", 1) for a in sys.argv[3:]); random.seed(1); out = {"date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1)}
    out["versions"] = {k: subprocess.run([b, "--version"], capture_output=True, text=True).stdout.strip() for k, b in B.items()}
    D = {k: {} for k in B}
    for _ in range(9):
        for k in random.sample(sorted(B), len(B)): [D[k].setdefault(a, []).append(v) for a, v in disk(B[k]).items()]
    out["disk_mib_per_s_median"] = {a: {k: round(sorted(D[k][a])[4]) for k in B} for a in D[next(iter(B))]}
    for tag, f in {"96 MiB overlay": lambda b: large(b, 12), f"{n} rewinds, alpine 1 vCPU": lambda b: cycles(b, "alpine", ["--snapshot"], n, "mark"), f"{n // 4} rewinds, ubuntu 4 vCPU 512 MiB": lambda b: cycles(b, "ubuntu", ["--cpus", "4", "--mem", "512"], n // 4, "mark"), f"{n // 4} restores, alpine 1 vCPU": lambda b: cycles(b, "alpine", ["--snapshot"], n // 4, "restore"), f"{4 * n} bare rewinds": lambda b: bare(b, 4 * n)}.items():
        out[tag] = {k: f(B[k]) for k in B}
    last = list(B)[-1]; out[f"{n} atomic groups of 3, ubuntu 1 vCPU"] = {last: groups(B[last], n)}
    pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=1) + "\n"); print(json.dumps(out))
main()
