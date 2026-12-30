#!/usr/bin/env python3
"""Interleaved A/B of checkpoint operations in two bloodbox builds, so that both see the same machine load.
Usage: python3 -I bench/marks.py OLD_BINARY NEW_BINARY [OUT.json]      (each binary next to its own images)
Every rollback is verified. Order alternates per round. Memory is the system-wide change per VM, not a process figure."""
import json, os, pathlib, random, re, subprocess, sys, time
now = time.perf_counter
class Serve:
    def __init__(self, bb, image, *o): self.p = subprocess.Popen([bb, "serve", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **k):
        t = now(); self.p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); self.ms = (now() - t) * 1e3
        assert r["ok"] and not r.get("code"), (op, r); return r
    def t(self, op, **k): self(op, **k); return self.ms
    def close(self): self.p.stdin.close(); self.p.wait()
def pages():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1]) / 2**20; g = lambda k: ps * int(re.search(k + r":\s+(\d+)", o)[1])
    return g("Anonymous pages") + g("Pages wired down") + g("Pages occupied by compressor"), g("File-backed pages")
def latency(B, R, tag, image, opts, dirty, n):
    S = {k: Serve(b, image, "--checkpoints", *opts) for k, b in B.items()}; name = f"ab{os.getpid()}"; touch = "dd if=/dev/zero of=/tmp/w bs=1048576 count=32 conv=notrunc 2>/dev/null"
    add = lambda k, op, v: R[k].setdefault(f"{tag}: {op}", []).append(v)
    for s in S.values(): s("exec", cmd=f"head -c {dirty << 20} /dev/urandom > /tmp/dirty; {touch}"); s("write", path="f", content="old")
    try:
        for i in range(n + 2):
            for k in random.sample(sorted(S), 2):
                s = S[k]; old = lambda v: v("read", path="f")["content"] == "old"; rec = {}
                rec["mark"] = s.t("mark"); rec["first 32 MiB of writes after mark"] = s.t("exec", cmd=touch); s("write", path="f", content="new"); rec["rewind"] = s.t("rewind"); assert old(s); rec["unmark"] = s.t("unmark")
                rec["32 MiB of writes, no mark"] = s.t("exec", cmd=touch)
                t = now(); s("mark"); s("write", path="f", content="new"); s("exec", cmd="cat f"); s("rewind"); s("unmark"); rec["undone attempt: mark, write, exec, rewind, unmark"] = (now() - t) * 1e3; assert old(s)
                rec["snapshot"] = s.t("snapshot", name=name); s("write", path="f", content="new"); rec["restore"] = s.t("restore", name=name); assert old(s)
                t = now(); b = Serve(B[k], image, "--from", name); assert old(b); rec["new branch to first result"] = (now() - t) * 1e3; b.close(); s("delete", name=name)
                if i >= 2: [add(k, a, v) for a, v in rec.items()]
    finally:
        for k, s in S.items(): s.close(); subprocess.run([B[k], "delete", image, name], capture_output=True)
def memory(B, R, rounds, n=16):
    for _ in range(rounds):
        for k in random.sample(sorted(B), 2):
            vs = [Serve(B[k], "alpine", "--checkpoints", "--snapshot") for _ in range(n)]
            for v in vs: v("exec", cmd="head -c 41943040 /dev/urandom > /tmp/d")
            time.sleep(.3); a0, f0 = pages()
            for v in vs: v("mark")
            time.sleep(.3); a1, f1 = pages()
            for v in vs: v("exec", cmd="dd if=/dev/zero of=/tmp/d bs=1048576 count=8 conv=notrunc 2>/dev/null")
            time.sleep(.3); a2, f2 = pages()
            for v in vs: v.close()
            time.sleep(.3)
            for name, a, f in (("a new mark", a1 - a0, f1 - f0), ("a mark and 8 MiB of changes", a2 - a0, f2 - f0)): R[k].setdefault(f"MiB per VM for {name}: anonymous", []).append(a / n); R[k].setdefault(f"MiB per VM for {name}: file cache", []).append(f / n)
def main():
    B = {"old": sys.argv[1], "new": sys.argv[2]}; R = {k: {} for k in B}; random.seed(1)
    latency(B, R, "alpine template 1 vCPU", "alpine", ["--snapshot"], 1, 40); latency(B, R, "ubuntu template 1 vCPU", "ubuntu", ["--snapshot"], 1, 40)
    latency(B, R, "ubuntu 4 vCPU 1 GiB, 128 MiB dirty", "ubuntu", ["--cpus", "4", "--mem", "1024"], 128, 15); memory(B, R, 7)
    out = {"old": subprocess.run([B["old"], "--version"], capture_output=True, text=True).stdout.strip(), "new": subprocess.run([B["new"], "--version"], capture_output=True, text=True).stdout.strip(), "date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1), "unit": "ms unless stated"}
    for name in R["old"]:
        out[name] = {}
        for k in B: x = sorted(R[k][name]); out[name][k] = {"n": len(x), "p50": round(x[len(x) // 2], 2), "p95": round(x[int(len(x) * .95)], 2), "p99": round(x[int(len(x) * .99)], 2)}
        if "MiB per" not in name: out[name]["change_p50"] = f"{(out[name]['new']['p50'] / out[name]['old']['p50'] - 1) * 100:+.0f}%"
    j = "{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in out.items()) + "\n}\n"; print(j, end="")
    if len(sys.argv) > 3: pathlib.Path(sys.argv[3]).write_text(j)
main()
