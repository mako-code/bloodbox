#!/usr/bin/env python3
"""Random run_steps groups, each compared with the same steps as single requests to a second VM.
Usage: python3 -I bench/steps_stress.py [SECONDS] [OUT.json]
Compared after every group: each result with all its fields but the time, all files with their content, mode and type, and the unread
output of a live process. The second VM goes back with mark and rewind where the group has to. Now and then the VM is killed in the
middle of a group, and has to leave nothing on the host."""
import base64, concurrent.futures as cf, json, os, pathlib, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
TREE = "find . -type f | sort | xargs -r md5sum; find . | sort | xargs stat -c '%n %a %F'; ls /tmp"
ERRORS = {2: "no such file or directory", 13: "permission denied", 20: "not a directory", 21: "is a directory", 40: "too many symbolic links", 18: "path escapes the workspace"}
b64 = lambda b: base64.b64encode(b).decode()


class VM:
    def __init__(self, image, cpus): self.p = subprocess.Popen([BB, "serve", "--checkpoints", "--cpus", str(cpus), image], stdin=-1, stdout=-1)
    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def __call__(self, op, **kw): self.send(op, **kw); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def tree(self): r = self.ok("exec", cmd=TREE, limit=1 << 20); assert r["code"] == 0, r; return r["stdout"]
    def close(self): self.p.stdin.close(); assert self.p.wait(20) == 0
    def kill(self): self.p.kill(); self.p.wait(); self.p.stdin.close(); self.p.stdout.close()


def name(rng): return rng.choice(("a", "b", "c", "d/a", "d/b", "d/e/f", "d", "l", "x" * 200))
def step(rng, calm=False):
    """calm: one that works whatever came before."""
    k, f = rng.random(), rng.choice("xyz") if calm else name(rng)
    if calm and .33 <= k < .66: return {"op": "exec", "cmd": rng.choice((f"cat {f} 2>/dev/null; true", f"printf more >> {f}", f"rm -f {f}; echo new > {f}", f"seq 5000 > {f}; wc -l {f}"))}
    if calm and k >= .66: return {"op": "read", "path": "keep", "offset": rng.randrange(9)}
    if k < .33: return {"op": "write", "path": f, "data": b64(rng.randbytes(rng.choice((0, 1, 50, 4096, 4097, 20000)))), "base64": True} if rng.random() < .7 else {"op": "write", "path": f, "data": rng.choice(("", "text\n", "é\0\t" * 99))}
    if k < .66: return {"op": "read", "path": f} | ({"offset": rng.choice((0, 1, 49, 50, 4096, 1 << 40))} if rng.random() < .5 else {})
    cmd = rng.choice((f"cat {f}", f"printf more >> {f}", f"rm -rf {f}", "mkdir -p d/e", f"ln -sf a l", f"mv {f} {name(rng)}", f"chmod {rng.choice((600, 444, 755, 0))} {f}", "exit 3", "kill -9 $$", "head -c 90000 /dev/zero; head -c 70000 /dev/zero | tr '\\0' e >&2",
                      "echo $V; echo t > /tmp/$V", "(sleep 100 & sleep 100) >/dev/null 2>&1 & echo left", "ls d /tmp", "kill -9 -1", "echo err >&2; false"))
    return {"op": "exec", "cmd": cmd, "env": {"V": f"v{rng.randrange(3)}"}} if rng.random() < .8 else {"op": "exec", "argv": ["cat", "-", "a"], "stdin": b64(rng.randbytes(3000)), "stdin_base64": True}


def single(vm, s, limit, capture):
    """What the group has to report for this step."""
    s = dict(s); op = s.pop("op")
    if op == "exec":
        r = vm.ok("exec", limit=limit, capture=capture, base64=True, **s); return r | {"ok": not r["code"]}
    if op == "read": r = vm("read", limit=limit, encoding="base64", **s)
    else: r = vm("write", path=s["path"], data=s["data"], base64=s.get("base64", False))
    out, err, more = "", b"", {}
    if not r["ok"]: err = f"bloodbox: {s['path']}: {ERRORS[r['errno']]}\n".encode()
    elif op == "read":
        out = r["content"]
        if r["truncated"]: more["stdout_total_bytes"] = r["size"] - s.get("offset", 0)
    if len(err) > limit: more["stderr_total_bytes"] = len(err)
    return {"ok": r["ok"], "code": int(not r["ok"]), "stdout": out, "stderr": b64(err[:limit]), "stdout_bytes": len(base64.b64decode(out)), "stderr_bytes": len(err[:limit]), "timed_out": False,
            "stdout_truncated": "stdout_total_bytes" in more, "stderr_truncated": "stderr_total_bytes" in more, **more}


def pair(image, cpus, seed, until):
    rng, n = random.Random(seed), dict.fromkeys(("groups", "steps", "rolled_back", "failed", "timed_out", "refused", "vms", "killed", "rewinds", "pipe_bytes"), 0)
    while time.time() < until:
        a, b = VM(image, cpus), VM(image, cpus); n["vms"] += 2; marked = False
        for v in (a, b): v.ok("process_start", process=5, cmd="exec cat"); v.ok("write", path="keep", content="always here\n"); assert v.ok("info")["run_steps"]
        for turn in range(rng.randrange(20, 80)):
            if time.time() > until: break
            calm = rng.random() < .5; steps = [step(rng, calm) for _ in range(rng.choice((1, 2, 5, 12, 12, 12)))]; limit, cap = rng.choice((1, 7, 300, 16384)), rng.choice(("head", "tail", "head_tail")); stop, atomic = rng.random() < .5, rng.random() < .7; dry = atomic and rng.random() < .2
            late = rng.random() < .04; ask = 1500 if late else 60000
            if late: steps.insert(rng.randrange(len(steps) + 1), {"op": "exec", "cmd": "printf z; sleep 77"})
            if rng.random() < .05:
                bad = [*steps, rng.choice(({"op": "read", "path": "../x"}, {"op": "edit", "path": "a"}, {"op": "write", "path": "a", "data": "=", "base64": True}))]; r = a("run_steps", steps=bad, atomic=False); assert not r["ok"] and "results" not in r; n["refused"] += 1; assert a.tree() == b.tree()
            unread = rng.randbytes(rng.choice((0, 10, 5000)))
            for v in (a, b): v.ok("process_io", process=5, stdin=b64(unread), stdin_base64=True, max_bytes=0)
            if atomic: b.ok("mark", name="group")
            r = a("run_steps", steps=steps, limit=limit, capture=cap, base64=True, stop_on_error=stop, atomic=atomic, dry_run=dry, timeout_ms=ask); assert "results" in r, r
            want = []
            for s in steps:
                if "sleep 77" in s.get("cmd", ""): want.append({"code": 124}); n["timed_out"] += 1; break
                want.append(single(b, s, limit, cap))
                if want[-1]["code"] and stop: break
            codes = [w["code"] for w in want]; slow = 124 in codes; undo = atomic and (dry or any(codes)); where = f"{image}/{cpus} seed {seed} group {n['groups']}: {json.dumps(steps)[:2000]}"
            assert (r["ok"], r["code"], r["timed_out"], r["rolled_back"], [x["code"] for x in r["results"]]) == (not any(codes), 124 if slow else next(filter(None, codes), 0), slow, undo, codes), (where, codes, str(r)[:1500])
            for i, (x, w) in enumerate(zip(r["results"], want)):
                if w == {"code": 124}: assert x["timed_out"] and x["stdout"] == "eg==", (where, x); continue
                x.pop("elapsed_us"); w.pop("elapsed_us", 0); assert x == w, (where, i, str(x)[:500], str(w)[:500])
            if atomic:
                if undo: b.ok("rewind", name="group")
                b.ok("unmark", name="group")
            alive = [v.ok("processes")["processes"][0]["running"] for v in (a, b)]
            if alive[0] != alive[1]: time.sleep(.05); alive = [v.ok("processes")["processes"][0]["running"] for v in (a, b)] # one that was just killed may take a moment to be gone
            assert alive[0] == alive[1], (where, alive)
            for v in (a, b):
                got = b""
                if not alive[0]: v.ok("process_close", process=5); v.ok("process_start", process=5, cmd="exec cat"); continue # kill -9 -1 reaches it too
                while len(got) < len(unread): got += base64.b64decode(v.ok("process_io", process=5, base64=True, wait_ms=5000)["stdout"])
                assert got == unread, where
            n["pipe_bytes"] += len(unread) * alive[0]; n["groups"] += 1; n["steps"] += len(codes); n["rolled_back"] += undo; n["failed"] += any(codes)
            assert (x := a.tree()) == (y := b.tree()), (where, x[-800:], y[-800:])
            if rng.random() < .08:
                op = "rewind" if marked else "mark"; marked = True; n["rewinds"] += op == "rewind"
                for v in (a, b): v.ok(op)
                assert a.tree() == b.tree(), where
        if rng.random() < .4: a.send("run_steps", steps=[step(rng) for _ in range(60)], stop_on_error=False); time.sleep(rng.random() * .01); a.kill(); n["killed"] += 1
        else: a.close()
        b.close()
    return n


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 45; before = set(os.listdir(TOP / "build/tmp")); until, seed = time.time() + secs, random.randrange(1 << 32)
    with cf.ThreadPoolExecutor(4) as ex: rs = list(ex.map(lambda x: pair(*x[1], seed + x[0], until), enumerate((i, c) for i in ("alpine", "ubuntu") for c in (1, 4))))
    subprocess.run([BB, "serve", "--checkpoints", "alpine"], stdin=subprocess.DEVNULL, check=True) # sweeps up after killed ones
    left = sorted(set(os.listdir(TOP / "build/tmp")) - before)
    out = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "seconds": secs, "seed": seed, "pairs": "alpine and ubuntu, 1 and 4 vCPU", **{k: sum(r[k] for r in rs) for k in rs[0]}, "mismatches": 0, "files_left": left}
    print(json.dumps(out)); assert not left
    if len(sys.argv) > 2: pathlib.Path(sys.argv[2]).write_text(json.dumps(out, indent=1) + "\n")


main()
