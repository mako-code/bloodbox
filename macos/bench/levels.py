#!/usr/bin/env python3
"""Savepoints of two builds: python3 -I bench/levels.py OLD_BINARY NEW_BINARY [OUT.json]   (each binary next to its own images)
Both take turns and every rollback is checked. Memory is the change of anonymous, wired and compressed pages of the whole system per VM, because a process is not charged for all of it; next to it what the new build says itself."""
import json, os, pathlib, random, re, statistics, subprocess, sys, time
now = time.perf_counter


class VM:
    def __init__(self, bb, image, *o): self.p = subprocess.Popen([bb, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:200], r); return r
    def save(self): return self("savepoint")["ticket"]
    def close(self): self.p.stdin.close(); self.p.wait()
def pages(): o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1]) / 2**20; return ps * sum(int(re.search(k + r":\s+(\d+)", o)[1]) for k in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"))
def cpu(p): t = subprocess.run(["ps", "-o", "cputime=", "-p", str(p.pid)], capture_output=True, text=True).stdout.strip(); m, s = t.rsplit(":", 1); return int(m.split(":")[-1]) * 60 + float(s)


def times(B, image, cpus, mem, n=40):
    S = {k: VM(b, image, "--cpus", cpus, "--mem", mem) for k, b in B.items()}; R = {}; true = [{"op": "exec", "cmd": "true"}]
    for s in S.values(): s("exec", cmd="head -c 67108864 /dev/zero | tr '\\0' x > /tmp/big; echo base > f; sync")
    for i in range(-3, n):
        for k in random.sample(sorted(S), 2):
            s = S[k]
            def t(name, f): a = now(); r = f(); i >= 0 and R.setdefault(name, {}).setdefault(k, []).append((now() - a) * 1e3); return r
            a = t("savepoint", s.save); t("first write after it", lambda: s("write", path="f", content="new")); t("then exec", lambda: s("exec", cmd="true")); b = t("second savepoint", s.save); s("exec", cmd="true"); t("release", lambda: s("release", ticket=b)); t("rollback", lambda: s("rollback", ticket=a))
            assert t("exec after rollback", lambda: s("exec", cmd="cat f"))["stdout"] == "base\n"; t("trial of true", lambda: s("trial", language="exec", cmd="true")); t("group of true, kept", lambda: s("run_steps", steps=true)); t("group of true, undone", lambda: s("run_steps", steps=true, dry_run=True))
            def tower():
                x = []
                for j in range(16): x.append(s.save()); s("write", path="f", content=str(j))
                for j in reversed(range(16)): assert s("read", path="f")["content"] == str(j); s("rollback", ticket=x[j])
            if i % 4 == 0:
                dd = "dd if=/dev/zero of=%s bs=1M count=64 %s 2>/dev/null"; t("16 levels with a write in each, all rolled back", tower); t("64 MiB of RAM written, no level", lambda: s("exec", cmd=dd % ("/tmp/big", "conv=notrunc"))); a = s.save(); t("the same after a savepoint", lambda: s("exec", cmd=dd % ("/tmp/big", "conv=notrunc")))
                t("rollback of that", lambda: s("rollback", ticket=a)); a = s.save(); t("64 MiB of disk written after a savepoint", lambda: s("exec", cmd=dd % ("big", "") + "; sync")); t("rollback of that disk", lambda: s("rollback", ticket=a))
    for k, s in S.items():
        c = cpu(s.p)
        for _ in range(400): a = s.save(); s("exec", cmd="true"); s("rollback", ticket=a)
        R.setdefault("CPU, us per savepoint, exec and rollback", {})[k] = [(cpu(s.p) - c) / 400 * 1e6]; s.close()
    return {w: {k: round(statistics.median(v[k]), 3) for k in B} for w, v in R.items()}


def memory(B, rounds=3, n=6):
    ready = "head -c 4194304 /dev/urandom > /tmp/s; cp /tmp/s /tmp/v; cp /tmp/s v; sync"; put = lambda path: f"dd if=/tmp/s of={path} bs=64k conv=notrunc 2>/dev/null; sync"
    ways = {"nothing but one command": "true", "4 MiB in RAM, the same in every level": put("/tmp/v"), "4 MiB on disk, the same in every level": put("v"), "4 MiB in RAM, different in every level": "head -c 4194304 /dev/urandom > /tmp/v"}; R = {}
    for _ in range(rounds):
        for w in ways:
            for k in random.sample(sorted(B), 2):
                vs = [VM(B[k], "alpine") for _ in range(n)]
                for v in vs: v("exec", cmd=ready)
                time.sleep(.5); a = pages()
                for i in range(16):
                    for v in vs: v.save(); v("exec", cmd=ways[w])
                time.sleep(.5); x = R.setdefault(w, {}); x.setdefault(k, []).append((pages() - a) / n)
                if k == "new": i = vs[0]("info"); x["reported, RAM"] = [i["savepoint_memory_bytes"] / 2**20]; x["reported, disk"] = [i["savepoint_disk_bytes"] / 2**20]
                for v in vs: v.close()
                time.sleep(.3)
    return {w: {k: round(statistics.median(v), 1) for k, v in x.items()} for w, x in R.items()}


def main():
    B = {"old": sys.argv[1], "new": sys.argv[2]}; random.seed(2)
    out = {"date": time.strftime("%Y-%m-%d"), **{k: subprocess.run([b, "--version"], capture_output=True, text=True).stdout.strip() for k, b in B.items()}, "load_average": round(os.getloadavg()[0], 1), "alpine, 1 vCPU, median ms": times(B, "alpine", "1", "256"), "ubuntu, 4 vCPU, 1 GiB, median ms": times(B, "ubuntu", "4", "1024"), "MiB per VM for 16 levels": memory(B)}
    text = json.dumps(out, indent=1); len(sys.argv) > 3 and pathlib.Path(sys.argv[3]).write_text(text + "\n")
    for c, x in out.items(): print(c, x if not isinstance(x, dict) else ""); isinstance(x, dict) and [print(f"   {w:50s}", *(f"{k} {v}" for k, v in y.items())) for w, y in x.items()]


main()
