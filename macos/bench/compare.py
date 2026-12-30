#!/usr/bin/env python3
"""Interleaved A/B of two bloodbox builds, so that both see the same machine load.
Usage: python3 -I bench/compare.py OLD_BINARY NEW_BINARY [OUT.json]"""
import json, pathlib, re, subprocess, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import workload
now = time.perf_counter

class Serve:
    def __init__(self, bb, *a): self.p = subprocess.Popen([bb, "serve", *a], stdin=-1, stdout=-1)
    def send(self, cmd): self.p.stdin.write(json.dumps({"op": "exec", "cmd": cmd, "timeout_ms": 60000}).encode() + b"\n"); self.p.stdin.flush()
    def recv(self): return json.loads(self.p.stdout.readline())["stdout"]
    def __call__(self, cmd): self.send(cmd); return self.recv()
    def close(self): self.p.stdin.close(); self.p.wait()

def sysmem():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1])
    return ps / 2**20 * sum(int(re.search(k + r":\s+(\d+)", o)[1]) for k in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"))

def main():
    B = {"old": sys.argv[1], "new": sys.argv[2]}; R = {k: {} for k in B}
    add = lambda k, name, *v: R[k].setdefault(name, []).extend(v)
    for image in ("alpine", "ubuntu"):
        for mode in ([], ["--snapshot"]):
            tag = f"{image}_{'snapshot' if mode else 'cold'}"
            for i in range(43):
                for k in B:
                    t = now(); r = subprocess.run([B[k], "run", *mode, image, "printf ready"], capture_output=True); dt = (now() - t) * 1e3
                    assert r.stdout == b"ready", r
                    if i >= 3: add(k, tag + "_run_ms", dt)
            for i in range(43):
                for k in B:
                    t = now(); s = Serve(B[k], *mode, image); assert s("printf ready") == "ready"; dt = (now() - t) * 1e3; s.close()
                    if i >= 3: add(k, tag + "_serve_first_ms", dt)
        for _ in range(4):
            for k in B:
                s = Serve(B[k], "--snapshot", image); add(k, image + "_warm_5_calls_ms", *(u / 1e3 for u in workload.replay(100, s))); s.close()
    fill = "truncate -s 400M z && cat z >/dev/null"
    for name, mode, n, cmd, wait, trials in (("cold", [], 60, ":", .4, 5), ("snapshot", ["--snapshot"], 60, ":", .4, 5), ("filled_then_6s_idle", [], 20, fill, 6, 2)):
        for _ in range(trials):
            for k in B:
                m0 = sysmem(); vs = [Serve(B[k], *mode, "alpine") for _ in range(n)]
                for v in vs: v.send(cmd)
                for v in vs: v.recv()
                time.sleep(wait); m1 = sysmem()
                for v in vs: v.p.stdin.close()
                for v in vs: v.p.wait()
                time.sleep(.4); add(k, f"system_mib_per_vm_{name}", (m1 - m0) / n, (m1 - sysmem()) / n)
    out = {}
    for name in R["old"]:
        out[name] = {}
        for k in B: x = sorted(R[k][name]); out[name][k] = {"n": len(x), "p50": round(x[len(x) // 2], 3), "p95": round(x[int(len(x) * .95)], 3)}
        out[name]["change_p50"] = f"{(out[name]['new']['p50'] / out[name]['old']['p50'] - 1) * 100:+.0f}%"
    j = "{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in out.items()) + "\n}\n"
    print(j, end="")
    if len(sys.argv) > 3: pathlib.Path(sys.argv[3]).write_text(j)
main()
