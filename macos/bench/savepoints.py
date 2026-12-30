#!/usr/bin/env python3
"""Nested savepoints: python3 -I bench/savepoints.py [OUT.json]
Times are those seen by the client; every rollback is verified. CPU time is that of the whole VMM process, guest included. Memory is the change of anonymous, wired and compressed pages of the whole
system per VM, because macOS does not charge a process for pages that only an older level still holds. Other programs change it too, so these are medians of several rounds."""
import json, os, pathlib, random, re, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent; BB = str(TOP / "build/bloodbox"); now = time.perf_counter


class VM:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def save(self): return self("savepoint")["ticket"]
    def cpu(self): t = subprocess.run(["ps", "-o", "cputime=", "-p", str(self.p.pid)], capture_output=True, text=True).stdout.strip(); m, s = t.rsplit(":", 1); return int(m.split(":")[-1]) * 60 + float(s)
    def close(self): self.p.stdin.close(); self.p.wait()


def dist(v): s = sorted(v); return {**{f"p{q}": round(s[int((len(s) - 1) * q / 100)], 3) for q in (50, 95)}, "n": len(v)}
def pages(): o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1]) / 2**20; return ps * sum(int(re.search(k + r":\s+(\d+)", o)[1]) for k in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"))


def measure(image, opts):
    R, out = {}, {}; vm = VM(image, *opts); vm("write", path="f", content="base"); vm("shell", source="n=1")
    def t(name, f): a = now(); r = f(); R.setdefault(name, []).append((now() - a) * 1e3); return r
    a = now(); first = vm.save(); out["the first savepoint of a VM"] = round((now() - a) * 1e3, 3); vm("release", ticket=first)
    for depth in (1, 8, 16):
        below = [vm.save() for _ in range(depth - 1)]; at = f"depth {depth}: "
        for i in range(120):
            k = t(at + "savepoint", vm.save); t(at + "first write after it", lambda: vm("write", path="f", content="new")); vm("shell", source="n=2")
            if i % 2: t(at + "release", lambda: vm("release", ticket=k)); vm("write", path="f", content="base"); vm("shell", source="n=1")
            else: t(at + "rollback", lambda: vm("rollback", ticket=k)); t(at + "first command after rollback", lambda: vm("exec", cmd="true")); assert vm("read", path="f")["content"] == "base" and vm("shell", source="echo $n")["stdout"] == "1\n"
        for i in range(60):
            t(at + "trial of true", lambda: vm("trial", language="exec", cmd="true")); t(at + "atomic group of true, kept", lambda: vm("run_steps", steps=[{"op": "exec", "cmd": "true"}])); t(at + "atomic group of true, dry run", lambda: vm("run_steps", steps=[{"op": "exec", "cmd": "true"}], dry_run=True))
        for k in reversed(below): vm("release", ticket=k)
    def attempt(end):
        k = vm.save(); vm("write", path="f", content="new"); vm("exec", cmd="cat f"); vm(end, ticket=k)
    for _ in range(80): t("attempt: savepoint, write, exec, rollback", lambda: attempt("rollback")); t("attempt: savepoint, write, exec, release", lambda: attempt("release"))
    def tower():
        s = []
        for i in range(16): s.append(vm.save()); vm("write", path="f", content=str(i))
        for i in reversed(range(16)): assert vm("read", path="f")["content"] == str(i); vm("rollback", ticket=s[i])
    for _ in range(12): t("16 levels with a write in each, then all rolled back and checked", tower)
    vm("exec", cmd="head -c 67108864 /dev/zero | tr '\\0' x > /tmp/big")
    for _ in range(15):
        k = vm.save(); vm("exec", cmd="dd if=/dev/zero of=/tmp/big bs=1M count=64 conv=notrunc 2>/dev/null"); t("rollback of 64 MiB changed in RAM", lambda: vm("rollback", ticket=k)); assert vm("exec", cmd="head -c 1 /tmp/big")["stdout"] == "x"
        k = vm.save(); vm("exec", cmd="dd if=/dev/zero of=big bs=1M count=64 2>/dev/null; sync"); t("rollback of 64 MiB written to disk", lambda: vm("rollback", ticket=k)); assert vm("exec", cmd="ls")["stdout"] == "f\n"
    vm("exec", cmd="rm /tmp/big"); s = [vm.save() for _ in range(15)]
    for what, end in (("savepoint and rollback", "rollback"), ("savepoint and release", "release")):
        c, n = vm.cpu(), 1500
        for _ in range(n): vm(end, ticket=vm.save())
        out[f"CPU, us per {what} at depth 16"] = round((vm.cpu() - c) / n * 1e6)
    time.sleep(3); c = vm.cpu(); time.sleep(5); out["CPU, ms per second: idle with 15 levels"] = round((vm.cpu() - c) / 5 * 1e3, 2); vm.close()
    return {**{k: dist(v) for k, v in R.items()}, **out}


def memory(rounds=5, n=12):
    ways = {"nothing in them": "true", "a small file written in each": "echo %d > f", "the same 4 MiB in RAM written again in each": "head -c 4194304 /dev/zero > /tmp/z", "4 MiB of new data in RAM in each": "head -c 4194304 /dev/urandom > /tmp/z"}; R = {}
    for _ in range(rounds):
        for k in random.sample(list(ways), len(ways)):
            vs = [VM("alpine", "--mem", "256") for _ in range(n)]
            for v in vs: v("exec", cmd="head -c 4194304 /dev/urandom > /tmp/z; echo > f; sync")
            time.sleep(.4); a = pages()
            for v in vs: v.save()
            for i in range(16):
                for v in vs: v("exec", cmd=ways[k].replace("%d", str(i))); i < 15 and v.save()
            time.sleep(.4); R.setdefault(k, []).append((pages() - a) / n)
            for v in vs: v.close()
            time.sleep(.4)
    return {f"MiB per VM for 16 levels, {k}": {"median": round(statistics.median(v), 1), "min": round(min(v), 1), "max": round(max(v), 1)} for k, v in R.items()}


def main():
    random.seed(3); R = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1), "unit": "ms, seen by the client"}
    for image, cpus in (("alpine", 1), ("ubuntu", 1), ("ubuntu", 4)): R[f"{image}, {cpus} vCPU"] = measure(image, ("--cpus", str(cpus)))
    R["memory"] = memory()
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: " + ("{\n" + ",\n".join(f"  {json.dumps(a)}: {json.dumps(b)}" for a, b in v.items()) + "\n }" if isinstance(v, dict) else json.dumps(v)) for k, v in R.items()) + "\n}\n")
    for k, v in R.items(): print(k, v if not isinstance(v, dict) else "\n" + "\n".join(f"  {a:66s} " + (f"{b['p50']:9.3f} / {b['p95']:9.3f}" if isinstance(b, dict) and "p50" in b else str(b)) for a, b in v.items()))


main()
