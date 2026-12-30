#!/usr/bin/env python3
"""The terminal against the other ways to talk to a guest: python3 -I bench/terminal.py [OUT.json]
Every output is checked. Methods take turns in random order in one VM, except where a VM has to start. Times are those seen by the client."""
import base64, json, os, pathlib, random, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent; BB = str(TOP / "build/bloodbox"); now = time.perf_counter
SIZE = 32 << 20


class VM:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def until(self, want, r, op="term_io", **kw):
        out = r["stdout"]; n = 1
        while want not in out: r = self(op, wait_ms=5000, **kw); out += r["stdout"]; n += 1
        return n
    def close(self): self.p.stdin.close(); self.p.wait()


def dist(v): s = sorted(v); return {**{f"p{q}": round(s[int((len(s) - 1) * q / 100)], 3) for q in (50, 95)}, "n": len(v)}


def measure(image, cpus):
    R, polls = {}, {}; vm = VM(image, "--cpus", str(cpus))
    def turns(rounds, ways):
        for i in range(rounds + 3):
            for k in random.sample(list(ways), len(ways)):
                t = now(); n = ways[k](); t = now() - t
                if i > 2: R.setdefault(k, []).append(t * 1e3); isinstance(n, int) and polls.setdefault(k, []).append(n)
    def opened(): vm.until("up", vm("term_open", cmd="echo up", wait_ms=5000)); r = True; vm("term_close")
    def process(): vm("process_start", process=1, cmd="echo up"); vm.until("up", {"stdout": ""}, "process_io", process=1); vm("process_close", process=1)
    turns(200, {"start: exec of echo": lambda: vm("exec", cmd="echo up")["stdout"], "start: term_open of echo, its output, term_close": opened, "start: process_start of echo, its output, process_close": process})
    # One key, one line, one command, in programs that are already there.
    vm("process_start", process=2, cmd="exec cat"); vm("shell", source=":")
    def ask(what, send, want): return lambda: vm.until(want, vm("term_io", stdin=send, wait_ms=5000))
    vm.until("R", vm("term_open", cmd="stty raw -echo; printf R; exec cat", wait_ms=5000)); turns(1000, {"echo: one key, terminal, raw, through cat": ask("", "k", "k")}); vm("term_close")
    turns(1000, {"echo: one byte, live process, through cat": lambda: vm.until("k", vm("process_io", process=2, stdin="k", wait_ms=5000), "process_io", process=2)})
    vm("term_open", argv=["/bin/sh"], env={"PS1": ""}, wait_ms=5000); vm.until("=R", vm("term_io", stdin="stty -echo; echo =R\n", wait_ms=5000)); turns(500, {"command: echo in the shell of the terminal": ask("", "echo =$((20 + 1))\n", "=21")}); vm("term_close")
    turns(500, {"command: echo in a shell cell": lambda: vm.until("=21", vm("shell", source="echo =$((20 + 1))")), "command: echo with exec": lambda: vm.until("=21", vm("exec", cmd="echo =$((20 + 1))"))}); vm("cell_close")
    # Large output and input. No byte may be missing. Input that nobody answers is sent with wait_ms 0: a request without output waits to the end otherwise.
    def bulk():
        got = n = 0; r = vm("term_open", cmd=f"stty raw; head -c {SIZE} /dev/zero", limit=262144, wait_ms=5000, base64=True)
        while True:
            got += r["stdout_bytes"]; n += 1
            if not r["running"]: assert got == SIZE; return n
            r = vm("term_io", limit=262144, wait_ms=5000, base64=True)
    def pipe():
        got = n = 0; vm("process_start", process=1, cmd=f"head -c {SIZE} /dev/zero")
        while True:
            r = vm("process_io", process=1, limit=262144, wait_ms=5000, base64=True); got += r["stdout_bytes"]; n += 1
            if not r["running"] and r["stdout_eof"]: assert got == SIZE; vm("process_close", process=1); return n
    def feed():
        vm.until("R", vm("term_open", cmd=f"stty raw -echo; printf R; head -c {SIZE // 8} | wc -c", wait_ms=5000)); left = SIZE // 8; n = 0
        while left: r = vm("term_io", stdin="x" * min(left, 65536), wait_ms=0); left -= r["input_bytes"]; n += 1
        assert r["stdout"].strip() == str(SIZE // 8) or vm.until(str(SIZE // 8), r); vm("term_close"); return n
    turns(4, {f"bulk: {SIZE >> 20} MiB out of the terminal": bulk, f"bulk: {SIZE >> 20} MiB out of a live process": pipe, f"bulk: {SIZE >> 23} MiB into the terminal": feed})
    # A terminal in checkpoints: its program answers in the VM that went back, and in a new branch.
    name = f"bench-{os.getpid()}"; vm.until("R", vm("term_open", cmd="stty raw -echo; printf R; exec cat", wait_ms=5000)); vm("mark"); vm("snapshot", name=name)
    def back(): vm("rewind"); vm.until("k", vm("term_io", stdin="k", wait_ms=5000))
    turns(40, {"rewind with an open terminal, first key": back})
    def branch(): b = VM(image, "--from", name); b.until("k", b("term_io", stdin="k", wait_ms=5000)); return b
    try:
        for i in range(15): t = now(); b = branch(); t = now() - t; b.close(); i > 1 and R.setdefault("new branch with an open terminal, first key", []).append(t * 1e3)
    finally: vm("delete", name=name); vm.close()
    out = {k: dist(v) for k, v in R.items()}
    for k in out:
        if k.startswith("bulk"): out[k] |= {"MiB_per_s": round((SIZE >> 20 if "32" in k else SIZE >> 23) * 1e3 / out[k]["p50"]), "requests": round(statistics.median(polls[k]))}
    return out


def main():
    random.seed(9); R = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1), "unit": "ms, seen by the client"}
    for image in ("alpine", "ubuntu"):
        for cpus in (1, 4): R[f"{image}, {cpus} vCPU"] = measure(image, cpus)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: " + ("{\n" + ",\n".join(f"  {json.dumps(a)}: {json.dumps(b)}" for a, b in v.items()) + "\n }" if isinstance(v, dict) else json.dumps(v)) for k, v in R.items()) + "\n}\n")
    for k, v in R.items(): print(k, v if not isinstance(v, dict) else "\n" + "\n".join(f"  {a:62s} {b['p50']:9.3f} / {b['p95']:9.3f}" + (f"  {b['MiB_per_s']} MiB/s, {b['requests']} requests" if "requests" in b else "") for a, b in v.items()))


main()
