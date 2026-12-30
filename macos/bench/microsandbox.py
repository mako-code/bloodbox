#!/usr/bin/env python3
"""End-to-end comparison with an existing microsandbox CLI. Runs are interleaved and every output is checked.
Usage: MSB_HOME=/short/private/dir python3 -I bench/microsandbox.py MSB_BINARY [OUT.json]
Use an isolated MSB_HOME that already has the alpine image, so that no existing sandbox or image is involved.

Both: Alpine, 1 vCPU, 256 MiB, uid 1000, no reachable network, image cached, host file cache warm.
  run          one command in a new VM, from process spawn to exit: `msb run` against `bloodbox run`
  first result new long-lived VM until its first verified command: `msb create` + `msb exec` against `bloodbox serve` + exec
  warm loop    the five calls of workload.py in one running VM. The two interfaces differ: microsandbox is driven through
               `msb exec`, a new process per call, whose own start-up is reported as msb_cli_noop; bloodbox keeps a pipe open.
               A client library would avoid most of that cost, so this row compares the command lines, not the hypervisors.
  memory       system-wide anonymous + wired + compressed memory per idle VM after one command"""
import json, os, pathlib, re, subprocess, sys, time
TOP = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOP / "bench")); import workload
BB = str(TOP / "build/bloodbox"); MSB = sys.argv[1]; assert os.environ.get("MSB_HOME"), "set an isolated MSB_HOME"
LIMITS = ["--no-net", "-c", "1", "-m", "256M", "-u", "1000", "--pull", "never", "-q"]
now = time.perf_counter; R = {}
add = lambda k, name, v: R.setdefault(name, {}).setdefault(k, []).append(v * 1e3)
def out(*a):
    r = subprocess.run(a, capture_output=True, text=True); assert r.returncode == 0, (a, r); return r.stdout
class Serve:
    def __init__(self, *o): self.p = subprocess.Popen([BB, "serve", *o, "alpine"], stdin=-1, stdout=-1)
    def __call__(self, cmd): self.p.stdin.write(json.dumps({"op": "exec", "cmd": cmd}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())["stdout"]
    def close(self): self.p.stdin.close(); self.p.wait()
class Msb:
    n = 0
    def __init__(self): Msb.n += 1; self.name = f"bbcmp{os.getpid()}x{Msb.n}"; out(MSB, "create", *LIMITS, "-n", self.name, "alpine")
    def __call__(self, cmd): return out(MSB, "exec", self.name, "--", "/bin/sh", "-c", cmd)
    def close(self): out(MSB, "rm", "-f", "-q", self.name)
KINDS = {"microsandbox": Msb, "bloodbox cold": Serve, "bloodbox snapshot": lambda: Serve("--snapshot")}
RUN = {"microsandbox": [MSB, "run", *LIMITS, "alpine", "--", "/bin/sh", "-c", "printf ready"], "bloodbox cold": [BB, "run", "alpine", "printf ready"], "bloodbox snapshot": [BB, "run", "--snapshot", "alpine", "printf ready"]}
def sysmem():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1])
    return ps / 2**20 * sum(int(re.search(k + r":\s+(\d+)", o)[1]) for k in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"))
def main():
    for i in range(22):
        for k, a in RUN.items():
            t = now(); assert out(*a) == "ready"; d = now() - t
            if i >= 2: add(k, "run_ms", d)
        for k, make in KINDS.items():
            t = now(); vm = make(); assert vm("printf ready") == "ready"; d = now() - t; vm.close()
            if i >= 2: add(k, "first_result_ms", d)
        t = now(); out(MSB, "--version"); add("microsandbox", "msb_cli_noop_ms", now() - t)
    for _ in range(3):
        for k, make in KINDS.items():
            vm = make()
            for us in workload.replay(20, vm): add(k, "warm_5_calls_ms", us / 1e6)
            vm.close()
    mem = {}
    for _ in range(3):
        for k, make in KINDS.items():
            m0 = sysmem(); vs = [make() for _ in range(10)]
            for v in vs: assert v("printf ready") == "ready"
            time.sleep(.5); mem.setdefault(k, []).append(round((sysmem() - m0) / 10, 1))
            for v in vs: v.close()
            time.sleep(.5)
    q = lambda x, p: round(sorted(x)[min(len(x) - 1, int(p * len(x)))], 2)
    r = {"microsandbox": out(MSB, "--version").strip(), "bloodbox": out(BB, "--version").strip(), "date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1),
         **{n: {k: {"n": len(x), "p50": q(x, .5), "p95": q(x, .95)} for k, x in d.items()} for n, d in R.items()}, "system_mib_per_idle_vm_3_trials": mem}
    s = json.dumps(r, indent=1); s = re.sub(r"\{\s+(\"n\"[^{}]*?)\s+\}", lambda m: "{" + re.sub(r"\s+", " ", m[1]) + "}", s); print(s)
    if len(sys.argv) > 2: pathlib.Path(sys.argv[2]).write_text(s + "\n")
main()
