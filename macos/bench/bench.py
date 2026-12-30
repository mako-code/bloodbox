#!/usr/bin/env python3
"""Benchmarks on real VMs. Usage: python3 -I bench/bench.py [OUT.json]   (about half a minute)

Startup is wall clock seen by the caller: from just before posix_spawn of the bloodbox binary.
"cold" boots a kernel in a new VM; the host page cache is warm (dropping it needs root)."""
import json, os, pathlib, platform, re, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
sys.path.insert(0, str(TOP / "bench"))
import workload
now = time.perf_counter

def dist(ms):
    s = sorted(ms); q = lambda p: round(s[min(len(s) - 1, int(p * len(s)))], 3)
    return {"n": len(s), "min": round(s[0], 3), "p50": q(.5), "p95": q(.95), "p99": q(.99), "max": round(s[-1], 3)}

class Serve:
    def __init__(self, image, *opts):
        self.t0 = now()
        self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=-1, stdout=-1)
    def __call__(self, **kw):
        line = json.dumps(kw).encode() + b"\n"; t = now()
        self.p.stdin.write(line); self.p.stdin.flush(); r = self.p.stdout.readline(); dt = (now() - t) * 1e3
        r = json.loads(r); assert r["ok"], r
        return dt, r
    def close(self): self.p.stdin.close(); self.p.wait()

def startup(image, opts, n):
    whole, first, stats = [], [], []
    for i in range(n + 3):
        t = now(); r = subprocess.run([BB, "run", "--stats", *opts, image, "printf ready"], capture_output=True); dt = (now() - t) * 1e3
        assert r.stdout == b"ready" and r.returncode == 0, r
        s = Serve(image, *opts); _, x = s(op="exec", cmd="printf ready"); f = (now() - s.t0) * 1e3; assert x["stdout"] == "ready"; s.close()
        if i >= 3: whole.append(dt); first.append(f); stats.append(json.loads(r.stderr.splitlines()[-1]))
    med = lambda k: sorted(x[k] for x in stats)[len(stats) // 2]
    return {"run_to_exit_ms": dist(whole), "serve_to_first_result_ms": dist(first), "inner_ready_us_p50": med("ready_us"), "vm_exits_p50": med("vm_exits"), "footprint_mib_p50": round(med("footprint_bytes") / 2**20, 1)}

def agent_loop(image, opts, cold, warm):
    """workload.py: five checked /bin/sh -c calls. cold: new VM each time, from spawn to the fifth verified result."""
    first = []
    for i in range(cold + 2):
        s = Serve(image, *opts)
        for cmd, want in workload.STEPS:
            x = s(op="exec", cmd=cmd)[1]
            if (x["stdout"], x["stderr"], x["code"], x["timed_out"]) != (want, "", 0, False): raise RuntimeError(f"{cmd!r}: {x}")
        if i >= 2: first.append((now() - s.t0) * 1e3)
        s.close()
    s = Serve(image, *opts); us = workload.replay(warm, lambda cmd: s(op="exec", cmd=cmd)[1]["stdout"]); s.close()
    return {"new_vm_to_5_results_ms": dist(first), "warm_5_calls_ms": dist([u / 1e3 for u in us])}

def tools(image, opts, n):
    s = Serve(image, *opts); k1 = "x" * 1023 + "\n"; big = "y" * (1 << 20)
    s(op="write", path="k", content=k1); s(op="write", path="e", content="a" + k1); s(op="write", path="big", content=big)
    ab = ["a", "b"]
    def edit(i): return dict(op="edit", path="e", old=ab[i % 2] + "xxx", new=ab[(i + 1) % 2] + "xxx")
    ops = {"ping": lambda i: dict(op="ping"), "exec_printf_builtin": lambda i: dict(op="exec", cmd="printf ready"),
           "exec_cat_external": lambda i: dict(op="exec", cmd="cat /etc/hostname; :"), "exec_argv_cat": lambda i: dict(op="exec", argv=["cat", "/etc/hostname"]), "exec_argv_stdin_1KiB": lambda i: dict(op="exec", argv=["cat"], stdin=k1), "exec_pipeline": lambda i: dict(op="exec", cmd="ls -la /etc | grep pass | wc -l"),
           "read_1KiB": lambda i: dict(op="read", path="k"), "write_1KiB": lambda i: dict(op="write", path="k", content=k1), "edit_1KiB": edit}
    out = {}
    for name, f in ops.items():
        for i in range(20): s(**f(i))
        out[name] = dist([s(**f(i))[0] for i in range(n)])
    out["read_1MiB"] = dist([s(op="read", path="big")[0] for _ in range(50)]); out["write_1MiB"] = dist([s(op="write", path="big", content=big)[0] for _ in range(50)])
    i = s(op="info")[1]; out["footprint_mib_after"] = round(i["host_footprint_bytes"] / 2**20, 1); s.close()
    return out

def sysmem():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1])
    g = lambda k: int(re.search(k + r":\s+(\d+)", o)[1])
    return ps * (g("Anonymous pages") + g("Pages wired down") + g("Pages occupied by compressor"))

def density(opts, n, cmd="printf ready", trials=5, settle=.4):
    """System-wide counters are noisy on a machine in use, so: many VMs, several trials, sampled on both launch and exit."""
    deltas, answered, fps = [], [], []
    for _ in range(trials):
        m0 = sysmem(); t = now(); vs = [Serve("alpine", *opts) for _ in range(n)]
        for v in vs: v.p.stdin.write(json.dumps({"op": "exec", "cmd": cmd, "timeout_ms": 60000}).encode() + b"\n"); v.p.stdin.flush()
        for v in vs: assert json.loads(v.p.stdout.readline())["code"] == 0
        answered.append((now() - t) * 1e3); time.sleep(settle); m1 = sysmem()
        fps += [v(op="info")[1]["host_footprint_bytes"] / 2**20 for v in vs]; m1b = sysmem()
        for v in vs: v.p.stdin.close()
        for v in vs: v.p.wait()
        time.sleep(.4); deltas += [(m1 - m0) / n / 2**20, (m1b - sysmem()) / n / 2**20]
    deltas.sort(); med = lambda x: sorted(x)[len(x) // 2]
    return {"vms": n, "trials": trials, "all_answered_ms_p50": round(med(answered), 1), "system_mib_per_vm_median": round((deltas[trials - 1] + deltas[trials]) / 2, 1),
            "system_mib_per_vm_range": [round(deltas[0], 1), round(deltas[-1], 1)], "phys_footprint_mib_p50": round(med(fps), 1)}

def memory():
    m = {"note": "phys_footprint counts pages touched by both guest and VMM twice; system_mib is the change in anonymous+wired+compressed memory of the whole Mac"}
    m["cold_ready_footprint_by_ceiling_mib"] = {str(c): startup("alpine", ["--mem", str(c)], 5)["footprint_mib_p50"] for c in (64, 128, 256, 1024)}
    m["idle_cold"] = density([], 100); m["idle_snapshot"] = density(["--snapshot"], 100)
    fill = "truncate -s 400M z && cat z >/dev/null" # reading a sparse file fills the guest cache without writing to the SSD
    m["page_cache_filled_to_256mib_ceiling"] = density([], 24, fill, 3)
    m["same_after_6s_idle_cold"] = density([], 24, fill, 3, 6); m["same_after_6s_idle_snapshot"] = density(["--snapshot"], 24, fill, 3, 6)
    return m

def main():
    if sys.argv[1:2] == ["--memory"]: print(json.dumps(memory(), indent=1)); return
    sysctl = lambda k: subprocess.run(["sysctl", "-n", k], capture_output=True, text=True).stdout.strip()
    spawn = []
    for _ in range(50): t = now(); subprocess.run(["/usr/bin/true"], capture_output=True); spawn.append((now() - t) * 1e3)
    r = {"host": {"cpu": sysctl("machdep.cpu.brand_string"), "macos": platform.mac_ver()[0], "ram_gib": int(sysctl("hw.memsize")) >> 30, "load": os.getloadavg()[0]},
         "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "date": time.strftime("%Y-%m-%d"), "defaults": {"mem_mib": 256, "cpus": 1}, "baseline_spawn_usr_bin_true_ms": dist(spawn), "startup": {}, "agent_workload": {}, "tools_ms": {}, "memory": {}}
    for image in ("alpine", "ubuntu"):
        r["startup"][image] = {"cold": startup(image, [], 50), "snapshot": startup(image, ["--snapshot"], 50)}
        r["agent_workload"][image] = {"cold": agent_loop(image, [], 50, 500), "snapshot": agent_loop(image, ["--snapshot"], 50, 500)}
        r["tools_ms"][image] = {"cold": tools(image, [], 500), "snapshot": tools(image, ["--snapshot"], 500)}
    r["memory"] = memory()
    d = 'dd if=/dev/zero of=z bs=1M count=512 2>/dev/null; sync'
    s = Serve("alpine", "--mem", "256"); t = s(op="exec", cmd=d, timeout_ms=60000)[0]; r["disk_write_sync_mib_s"] = round(512 / t * 1e3)
    t = s(op="exec", cmd="cat z >/dev/null", timeout_ms=60000)[0]; r["disk_read_mib_s"] = round(512 / t * 1e3)
    s.close()
    j = json.dumps(r, indent=1); j = re.sub(r"\{\s+(\"n\"[^{}]*?)\s+\}", lambda m: "{" + re.sub(r"\s+", " ", m[1]) + "}", j)
    print(j)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text(j + "\n")
main()
