#!/usr/bin/env python3
"""Stress of the shared Python SDK (../../bloodbox.py) on real VMs, checked against a model on the host.
Usage: python3 macos/bench/sdk_stress.py [SECONDS] [OUT.json]     (default 30)"""
import collections, concurrent.futures as cf, json, os, pathlib, random, sys, threading, time, traceback, uuid
TOP = pathlib.Path(__file__).resolve().parent.parent; sys.path.insert(0, str(TOP.parent))
from bloodbox import Box, ToolError
IMAGES = ("alpine", "ubuntu"); COUNT = collections.Counter(); LAT = collections.defaultdict(list); MU = threading.Lock()
def timed(name, f, /, *a, **k):
    t = time.perf_counter(); r = f(*a, **k); dt = (time.perf_counter() - t) * 1e3
    with MU: COUNT[name] += 1; LAT[name].append(dt)
    return r
def state(box): return dict(x.split("  ")[::-1] for x in box.checked("exec", cmd="cat /tmp/note 2>/dev/null | sed 's/$/  .note/'; find . -type f | xargs -r sha256sum | sed 's,  ./,  ,'", limit=1 << 20)["stdout"].splitlines())
def eq(a, b, what=""):
    if a != b: raise AssertionError(f"{what}: {str(a)[:300]} != {str(b)[:300]}")

def transactions(seed, image, cpus, end):
    """Atomic batches and attempts that succeed, fail a check, raise, or time out. The state must be all or nothing."""
    rng = random.Random(seed)
    with Box(image, checkpoints=True, cpus=cpus) as box:
        box.write("n", "0"); box.write("bin", bytes(range(256)) * 40); box.checked("exec", cmd="echo 0 > /tmp/note"); n = 0
        while time.time() < end:
            before = state(box); new = n + 1
            good = [{"op": "edit", "path": "n", "old": str(n), "data": str(new)}, {"op": "write", "path": f"d/{new % 9}", "data": "é" * rng.randrange(9000)}, {"op": "exec", "cmd": f"echo {new} > /tmp/note; rm -f bin; echo gone > bin"}, {"op": "read_many", "paths": ["n", "bin"]},
                    {"op": "exec", "cmd": f"test $(cat n) = {new} && test $(cat /tmp/note) = {new}"}] # the check
            bad = rng.choice([{"op": "exec", "cmd": "exit 3"}, {"op": "edit", "path": "n", "old": "absent", "data": ""}, {"op": "read_many", "paths": ["n", "absent"]}, {"op": "read", "path": "absent"}, {"op": "exec", "cmd": "sleep 9", "timeout_ms": 30}, {"op": "write", "path": "../out", "data": ""}])
            kind = rng.randrange(5)
            if kind == 0: r = timed("atomic batch kept", box.batch, good, atomic=True); eq([x["ok"] for x in r], [True] * 5, "good batch"); n = new
            elif kind == 1:
                at = rng.randrange(6); r = timed("atomic batch undone", box.batch, good[:at] + [bad] + good[at:], atomic=True); eq(r[at]["ok"], False, bad); eq(state(box), before, f"undo of {bad}")
            else:
                class Failed(Exception): pass
                try:
                    with box.attempt() as a:
                        for g in good: box.checked(**{**g})
                        if kind == 2: box.checked(**bad)
                        elif kind == 3: a.commit()
                        if kind == 3 and rng.random() < .3: raise Failed
                    if kind == 3: n = new; COUNT["attempt kept"] += 1
                    else: eq(state(box), before, "attempt without commit"); COUNT["attempt without commit"] += 1
                except (ToolError, Failed): eq(state(box), before, "failed attempt"); COUNT["attempt undone by error"] += 1
            eq(box.read("n"), str(n), "counter"); eq(box.info()["cpus"], cpus)
            for op in ("unmark", "rewind"): eq(box.call(op)["ok"], False, f"no mark left behind: {op}")

def family(seed, image, cpus, end):
    """Forks of forks. Parents change, roll back or exit first; every member keeps exactly its own state."""
    rng = random.Random(seed)
    while time.time() < end:
        root = Box(image, checkpoints=True, cpus=cpus); live = [(root, None)]
        try:
            root.write("id", "root"); root.checked("exec", cmd="echo mem > /tmp/note; head -c 3000000 /dev/urandom > blob"); live = [(root, state(root))]
            for g in range(6):
                parent, want = live[rng.randrange(len(live))]; child = timed("fork", parent.fork); live.append((child, None)); eq(state(child), want, "child starts as parent"); eq(child.info()["cpus"], cpus)
                child.write("id", f"{g}"); child.checked("exec", cmd=f"echo {g} > /tmp/note; rm -f blob; sync"); live[-1] = (child, state(child))
                with parent.attempt(): parent.write("id", "speculation"); parent.checked("exec", cmd="rm -rf *; sync")
                for b, w in live: eq(state(b), w, "family member")
                if len(live) > 3: b, _ = live.pop(rng.randrange(len(live))); b.close(); COUNT["closed before its relatives"] += 1
        finally:
            for b, _ in live: b.close()

def named(seed, image, cpus, end):
    """Eight checkpoint workers on one image: colliding names, restores, and branches that outlive delete."""
    while time.time() < end:
        name = "sdk-" + uuid.uuid4().hex; gate = threading.Barrier(8)
        def worker(i):
            with Box(image, checkpoints=True) as b:
                b.write("w", str(i)); gate.wait(60); r = timed("snapshot", b.call, "snapshot", name=name); b.write("w", "later")
                if not r["ok"]: eq("exists" in r["error"], True, r)
                gate.wait(60); timed("restore", b.restore, name); w = b.read("w"); b.write("w", "again"); b.rewind(); eq(b.read("w"), w, "rewind to restored snapshot")
                with Box(image, snapshot=name, checkpoints=True) as c:
                    c.info(); gate.wait(60)
                    if r["ok"]: b.delete(name); COUNT["deleted under 8 branches"] += 1
                    gate.wait(60); eq(b.call("restore", name=name)["ok"], False, "deleted"); eq(c.read("w"), w, "branch after delete")
                    c.mark(); c.write("w", "x"); c.checked("exec", cmd="sync"); c.rewind(); c.unmark(); eq(c.read("w"), w); c.trim(); eq(c.read("w"), w)
                return r["ok"], w, i
        def guarded(i):
            try: return worker(i)
            except BaseException: gate.abort(); raise
        with cf.ThreadPoolExecutor(8) as ex: out = list(ex.map(guarded, range(8)))
        eq(sum(o[0] for o in out), 1, "exactly one creator"); eq({o[1] for o in out}, {str(o[2]) for o in out if o[0]}, "everyone restored the winner")

def shared(seed, image, cpus, end):
    """One Box used by many threads: an attempt excludes everyone else; large batches must not deadlock the pipes."""
    with Box(image, checkpoints=True, cpus=cpus) as box:
        box.write("log", ""); total = 0
        while time.time() < end:
            def add(i): return timed("threaded append", box.checked, "exec", cmd=f"echo {i} >> log")["ok"]
            def speculate(i):
                with box.attempt(): box.write("log", "lost"); time.sleep(.002); eq(box.read("log"), "lost", "isolation from other threads")
                return True
            with cf.ThreadPoolExecutor(8) as ex: eq(all(ex.map(lambda i: (speculate if i % 6 == 0 else add)(i), range(48))), True)
            total += 40; eq(len(box.read("log").split()), total, "appends lost or resurrected")
            big = timed("batch of 300, 9 MB back", box.batch, [{"op": "exec", "cmd": "head -c 30000 /dev/zero | tr '\\0' x", "limit": 40000}] * 300); eq({len(r["stdout"]) for r in big}, {30000})

def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 30; end = time.time() + seconds
    left = lambda: sorted(os.listdir(TOP / "build/tmp")) + [f"{i}/{n}" for i in IMAGES if (TOP / "build/checkpoints" / i).exists() for n in os.listdir(TOP / "build/checkpoints" / i)]
    before = left(); fds = len(os.listdir("/dev/fd")); res = {}; bad = 0
    jobs = {f"{f.__name__} {i} {c} vCPU": (f, n, i, c) for n, (f, i, c) in enumerate([(transactions, "alpine", 1), (transactions, "ubuntu", 4), (family, "alpine", 4), (family, "ubuntu", 1), (named, "alpine", 1), (named, "ubuntu", 1), (shared, "alpine", 2), (shared, "ubuntu", 1)])}
    with cf.ThreadPoolExecutor(len(jobs)) as ex:
        fs = {k: ex.submit(j[0], *j[1:], end) for k, j in jobs.items()}
        for k, f in fs.items():
            try: f.result(); res[k] = "passed"
            except Exception: bad += 1; res[k] = traceback.format_exc()[-1500:]
    time.sleep(.5); q = lambda v, p: round(sorted(v)[int((len(v) - 1) * p)], 2)
    r = {"seconds": seconds, "load_average": round(os.getloadavg()[0], 1), "jobs": res, "count": dict(sorted(COUNT.items())), "ms": {k: {"n": len(v), "p50": q(v, .5), "p99": q(v, .99), "max": q(v, 1)} for k, v in sorted(LAT.items())},
         "leftover_files": sorted(set(left()) - set(before)), "host_fds_leaked": len(os.listdir("/dev/fd")) - fds}
    print(json.dumps(r, indent=1).replace("\\n", "\n"))
    if len(sys.argv) > 2: pathlib.Path(sys.argv[2]).write_text(json.dumps(r, indent=1) + "\n")
    sys.exit(bool(bad or r["leftover_files"] or r["host_fds_leaked"]))
if __name__ == "__main__": main()
