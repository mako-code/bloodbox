#!/usr/bin/env python3
"""Latency of checkpoint operations and read_many. Usage: python3 -I bench/checkpoints.py [OUT.json]
Each round verifies the rolled back state. "dirty" is random data held in guest /tmp, i.e. extra RAM to capture."""
import json, os, pathlib, re, subprocess, sys, time
TOP = pathlib.Path(__file__).resolve().parent.parent; BB = str(TOP / "build/bloodbox"); now = time.perf_counter
def dist(x): s = sorted(x); return {"n": len(s), "p50": round(s[len(s) // 2], 3), "p95": round(s[int(len(s) * .95)], 3), "max": round(s[-1], 3)}
class Serve:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **k):
        t = now(); self.p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); dt = (now() - t) * 1e3
        assert r["ok"], (op, r); return dt, r
    def close(self): self.p.stdin.close(); self.p.wait()
def one(image, opts, dirty, n):
    T = {}; add = lambda k, v: T.setdefault(k, []).append(v); name = f"bench{os.getpid()}"; s = Serve(image, "--checkpoints", *opts)
    if dirty: s("exec", cmd=f"head -c {dirty << 20} /dev/urandom > /tmp/dirty")
    s("write", path="f", content="old"); cat = lambda v: v("exec", cmd="cat f")
    try:
        for i in range(n + 2):
            m = s("mark")[0]; s("write", path="f", content="new"); r = s("rewind")[0]; c, x = cat(s); assert x["stdout"] == "old"; u = s("unmark")[0]
            sn = s("snapshot", name=name)[0]; s("write", path="f", content="new"); rs = s("restore", name=name)[0]; assert cat(s)[1]["stdout"] == "old"
            t = now(); b = Serve(image, "--from", name); assert cat(b)[1]["stdout"] == "old"; br = (now() - t) * 1e3; b.close(); s("delete", name=name)
            if i >= 2: [add(k, v) for k, v in (("mark", m), ("rewind", r), ("first_command_after_rewind", c), ("unmark", u), ("snapshot_durable", sn), ("restore", rs), ("new_branch_to_first_result", br))]
    finally: s.close(); subprocess.run([BB, "delete", image, name], capture_output=True)
    return {k: dist(v) for k, v in T.items()}
def reads(image):
    s = Serve(image, "--snapshot"); names = [f"f{i}" for i in range(32)]
    for f in names: s("write", path=f, content=f * 500)
    many = []; single = []
    for _ in range(200):
        t, r = s("read_many", paths=names); assert [x["stdout"] for x in r["files"]] == [f * 500 for f in names]; many.append(t)
        single.append(sum(s("read", path=f)[0] for f in names))
    s.close(); return {"read_many_32_files": dist(many), "32_single_reads": dist(single)}
def main():
    r = {"version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1), "unit": "ms", "checkpoints": {
        "alpine, template, 1 vCPU": one("alpine", ["--snapshot"], 0, 50), "ubuntu, template, 1 vCPU": one("ubuntu", ["--snapshot"], 0, 50),
        "alpine, cold, 4 vCPU, 512 MiB": one("alpine", ["--cpus", "4", "--mem", "512"], 0, 30), "alpine, template, 64 MiB dirty": one("alpine", ["--snapshot"], 64, 20)},
        "files": {i: reads(i) for i in ("alpine", "ubuntu")}}
    s = re.sub(r"\{\s+(\"n\"[^{}]*?)\s+\}", lambda m: "{" + re.sub(r"\s+", " ", m[1]) + "}", json.dumps(r, indent=1)); print(s)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text(s + "\n")
main()
