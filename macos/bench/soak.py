#!/usr/bin/env python3
"""Sustained mixed load on real VMs, checked against a model kept on the host.
Usage: python3 -I bench/soak.py [SECONDS] [OUT.json]     (default 60; several VMs run at once)

Mixed: random write, edit, append, read, read_many, delete, checksum and parallel CPU commands, with mark, rewind,
snapshot, restore and concurrent branches in between. After every state change that matters the whole workspace is
compared with the model by SHA-256. Disk: one persistent disk written by many short VMs, a third of them killed with
SIGKILL after a sync, then checked by content and with e2fsck."""
import base64, collections, concurrent.futures as cf, copy, hashlib, json, os, pathlib, random, subprocess, sys, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")

class Serve:
    def __init__(self, image, *o):
        self.p = subprocess.Popen([BB, "serve", *o, image], stdin=-1, stdout=-1); self.lat = collections.defaultdict(list)
    def __call__(self, op, **k):
        t = time.perf_counter(); self.p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); self.p.stdin.flush()
        line = self.p.stdout.readline(); self.lat[op].append((time.perf_counter() - t) * 1e3)
        if not line: raise RuntimeError(f"VM lost during {op}, exit status {self.p.wait()}")
        return json.loads(line)
    def ok(self, op, **k):
        r = self(op, **k)
        if not r["ok"] or r.get("code"): raise RuntimeError(f"{op} {str(k)[:200]}: {str(r)[:300]}")
        return r
    def close(self): self.p.stdin.close(); return self.p.wait(30)
    def kill(self): self.p.kill(); self.p.wait()

def verify(vm, model):
    """Compare names and contents of the whole workspace with the model."""
    out = vm.ok("exec", cmd="find . -type f -name 'f*' -exec sha256sum {} +", limit=1 << 20)["stdout"]
    have = {l.split()[1][2:]: l.split()[0] for l in out.splitlines()}
    want = {k: hashlib.sha256(v).hexdigest() for k, v in model.items()}
    if have != want: raise AssertionError(f"workspace differs: {[k for k in have.keys() | want.keys() if have.get(k) != want.get(k)][:5]}")

CPU = "for i in $(seq {n}); do (a=0; i=0; while [ $i -lt 6000 ]; do i=$((i+1)); a=$(((a*31+i)%1000003)); done; echo $a) & done; wait"
def expect_cpu():
    a = 0
    for i in range(1, 6001): a = (a * 31 + i) % 1000003
    return str(a)
CPU_ANSWER = expect_cpu()

def mixed(seed, image, opts, cpus, seconds):
    rng = random.Random(seed); vm = Serve(image, "--checkpoints", *opts); model = {}; marks = {}; count = collections.Counter(); snap = f"soak{os.getpid()}x{seed}"; saved = None; b64 = lambda d: base64.b64encode(d).decode()
    end = time.time() + seconds
    try:
        while time.time() < end:
            op = rng.choices(["write", "edit", "append", "read", "read_many", "rm", "cpu", "verify", "mark", "rewind", "snapshot", "restore", "branch", "io", "group"], [30, 20, 10, 20, 8, 3, 3, 4, 2, 3, .4, .8, .5, 1, 12])[0]
            f = f"f{rng.randrange(40)}"; d = f"d{rng.randrange(4)}/{f}" if rng.random() < .5 else f; names = sorted(model)
            if op in ("edit", "append", "read", "read_many", "rm") and not names: continue
            if (op == "rewind" and not marks) or (op in ("restore", "branch") and saved is None): continue
            count[op] += 1
            if op == "write": data = rng.randbytes(rng.choice([0, 10, 1000, 5000, 70000, 600000])); vm.ok("write", path=d, content=b64(data), encoding="base64"); model[d] = data
            elif op == "append": n = rng.choice(names); data = rng.randbytes(388).hex().encode() if n == "ftext" else rng.randbytes(777); vm.ok("write", path=n, content=b64(data), encoding="base64", append=True); model[n] += data
            elif op == "edit":
                n = "ftext"; text = model.get(n, b"line\n" * 50).decode(); vm.ok("write", path=n, content=text + "MARK"); new = f"v{rng.random()}\n"; vm.ok("edit", path=n, old="MARK", new=new); model[n] = (text + new).encode()[-20000:]
                if len(text + new) > 20000: vm.ok("write", path=n, content=model[n].decode())
            elif op == "read":
                n = rng.choice(names); r = vm.ok("read", path=n, encoding="base64")
                if base64.b64decode(r["content"]) != model[n]: raise AssertionError(f"read {n}")
            elif op == "read_many":
                ps = rng.sample(names, min(len(names), 12)); r = vm.ok("read_many", paths=ps, limit=1 << 20, base64=True)
                if [base64.b64decode(x["stdout"]) for x in r["files"]] != [model[x] for x in ps]: raise AssertionError("read_many")
            elif op == "rm": n = rng.choice(names); vm.ok("exec", argv=["rm", n]); del model[n]
            elif op == "cpu":
                if vm.ok("exec", cmd=CPU.replace("{n}", str(cpus)))["stdout"].split() != [CPU_ANSWER] * cpus: raise AssertionError("cpu result")
            elif op == "io": vm.ok("exec", cmd="dd if=/dev/urandom of=big bs=1048576 count=40 2>/dev/null; md5sum big > s; sync; md5sum -c s >/dev/null && rm big s", timeout_ms=60000)
            elif op == "verify": verify(vm, model)
            elif op == "group": # several changes in one request that are kept, fail a check, are only tried, or run out of time
                new = dict(model); steps = []; how = rng.choice(["keep", "keep", "fail", "dry", "late", "loose"])
                for _ in range(rng.randrange(1, 9)):
                    n = f"f{rng.randrange(40)}"; data = rng.randbytes(rng.choice([0, 100, 5000, 20000])); new[n] = data; steps += [{"cmd": f"cat > {n}; echo x > /tmp/scratch", "stdin": b64(data), "stdin_base64": True}, {"argv": ["cat", n]}]
                if how == "fail": steps.insert(rng.randrange(len(steps) + 1), {"cmd": "exit 9"})
                if how == "late": steps.append({"cmd": "sleep 5"})
                r = vm("exec_many", commands=steps, base64=True, limit=rng.choice([64, 16000]), capture=rng.choice(["head", "tail", "head_tail"]), atomic=how != "loose", dry_run=how == "dry", timeout_ms=300 if how == "late" else 30000)
                if (r.get("ok"), r.get("rolled_back")) != {"keep": (True, False), "loose": (True, False), "fail": (False, True), "dry": (True, True), "late": (False, True)}[how]: raise AssertionError(f"group {how}: {str(r)[:300]}")
                if how in ("keep", "loose"): model = new
                count["group " + how] += 1
                if rng.random() < .3: verify(vm, model)
            elif op == "mark":
                k = f"m{rng.randrange(3)}"
                if k in marks: vm.ok("unmark", name=k)
                vm.ok("mark", name=k); marks[k] = dict(model)
            elif op == "rewind" and marks: k = rng.choice(sorted(marks)); vm.ok("rewind", name=k); model = dict(marks[k]); verify(vm, model); count["verify"] += 1
            elif op == "snapshot":
                if saved is not None: vm.ok("delete", name=snap)
                vm.ok("snapshot", name=snap); saved = dict(model)
            elif op == "restore" and saved is not None: vm.ok("restore", name=snap); model = dict(saved); verify(vm, model); count["verify"] += 1
            elif op == "branch" and saved is not None:
                count["branch VMs"] += 3; bs = [Serve(image, "--from", snap) for _ in range(3)]
                for i, b in enumerate(bs): verify(b, saved); b.ok("write", path="f0", content=f"branch{i}")
                for i, b in enumerate(bs): verify(b, {**saved, "f0": f"branch{i}".encode()}); b.close()
        verify(vm, model); i = vm.ok("info"); state = {k: round(i[k] / 2**20, 1) for k in ("host_footprint_bytes", "disk_blocks_bytes", "disk_file_bytes") if k in i} | {"disk_files": i.get("disk_files")}; rc = vm.close()
        if rc: raise RuntimeError(f"exit status {rc}")
    except BaseException: vm.kill(); raise
    finally: subprocess.run([BB, "delete", image, snap], capture_output=True)
    lat = {k: {"n": len(v), "p50": round(sorted(v)[len(v) // 2], 3), "p99": round(sorted(v)[int(len(v) * .99)], 3), "max": round(max(v), 1)} for k, v in sorted(vm.lat.items())}
    return {"image": image, "options": opts, "vcpus": cpus, "seed": seed, "operations": dict(count), "at_the_end_mib": state, "request_ms": lat}

def disk(seed, image, cpus, seconds):
    rng = random.Random(seed); path = TOP / f"build/tmp/soak-{os.getpid()}-{seed}.img"; model = {}; n = collections.Counter(); end = time.time() + seconds
    try:
        while time.time() < end:
            vm = Serve(image, "--disk", str(path), "--cpus", str(cpus))
            try:
                verify(vm, model)
                for _ in range(rng.randrange(1, 12)): f = f"f{rng.randrange(60)}"; data = rng.randbytes(rng.choice([100, 9000, 300000])); vm.ok("write", path=f, content=base64.b64encode(data).decode(), encoding="base64"); model[f] = data
                if rng.random() < 1 / 3:
                    vm.ok("exec", cmd="sync"); vm("write", path="junk", content="x" * 100000); vm.kill(); n["killed after sync"] += 1
                else:
                    if vm.close(): raise RuntimeError("bad exit")
                    n["clean exits"] += 1
            except BaseException: vm.kill(); raise
        vm = Serve(image, "--disk", str(path)); verify(vm, model); vm.close()
        fsck = subprocess.run([str(TOP / ".cache/tools/bin/e2fsck"), "-fn", str(path)], capture_output=True, text=True)
        if fsck.returncode: raise RuntimeError(fsck.stdout[-500:])
        return {"image": image, "vcpus": cpus, "seed": seed, "vm_lifetimes": dict(n), "files": len(model), "e2fsck": "clean"}
    finally: path.unlink(missing_ok=True)

def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 60
    jobs = {"mixed 1 vCPU alpine": (mixed, 1, "alpine", [], 1), "mixed 4 vCPU ubuntu": (mixed, 2, "ubuntu", ["--cpus", "4", "--mem", "512"], 4), "mixed 8 vCPU alpine": (mixed, 3, "alpine", ["--cpus", "8", "--mem", "1024"], 8),
            "mixed 1 vCPU ubuntu, from template": (mixed, 4, "ubuntu", ["--snapshot"], 1), "disk 1 vCPU alpine": (disk, 5, "alpine", 1), "disk 4 vCPU ubuntu": (disk, 6, "ubuntu", 4)}
    before = set(os.listdir(TOP / "build/tmp")); res, bad = {}, 0
    with cf.ThreadPoolExecutor(len(jobs)) as ex:
        fs = {k: ex.submit(j[0], *j[1:], seconds) for k, j in jobs.items()}
        for k, f in fs.items():
            try: res[k] = {"passed": True, **f.result()}
            except Exception: bad += 1; res[k] = {"passed": False, "error": traceback.format_exc()[-1200:]}
    time.sleep(.5); left = sorted(set(os.listdir(TOP / "build/tmp")) - before)
    r = {"version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "date": time.strftime("%Y-%m-%d"), "seconds": seconds, "load_average": round(os.getloadavg()[0], 1), "leftover_files": left, "jobs": res}
    if len(sys.argv) > 2: pathlib.Path(sys.argv[2]).write_text(json.dumps(r, indent=1) + "\n")
    for k, v in res.items(): print(("PASS " if v["passed"] else "FAIL ") + k, v.get("operations") or v.get("vm_lifetimes") or v.get("error"))
    print("leftovers:", left); sys.exit(bool(bad or left))
main()
