#!/usr/bin/env python3
"""Small developer tasks with Python, Node.js and GCC in real VMs: python3 -I bench/developer.py OUT.json [BLOCKS [TRIALS]]
Needs the images of scripts/setup-dev.sh. With MSB=/path/to/msb and an isolated MSB_HOME (see the README) the same work also runs in an
already installed microsandbox, from the same image layers. It is driven through its command line, one client process per command, whose own
start is reported too; bloodbox keeps a pipe open. So those rows compare what a script sees, not hypervisors. Its /tmp is an overlay on disk,
here it is a tmpfs, and it sets up a virtual network device even with --no-net.

The task (developer_tasks.py): write a program and run it, hash it, repair it, run it again, run it with other input. Every command is a new
process of uid 1000 in a real guest. Each answer is compared exactly, stderr must be empty and the status 0; a wrong one ends the benchmark.

Three ways to start: `cold` boots Linux, `snapshot` is the image's prepared snapshot, `warmed` a checkpoint saved after the task had run once,
so that the toolchain is already in guest memory. What preparing them costs is reported apart, under setup.
Per trial, always in a new VM:
  first_result    from starting the VM process to the first checked answer
  five_steps      from starting the VM process to the fifth
  warm_command    the last step again, five times
  warm_five_steps the whole task again with other numbers; grouped: the same as one exec_many
  mark, rewind    around that second task; afterwards the files of the first must be back, byte for byte
  teardown        from closing the pipe to the end of the process
Footprint is phys_footprint of the VM process, after the task and after 2.5 s without requests. Everything is 1 vCPU and 256 MiB.
Blocks repeat the experiment; within one, images and starts come in random order. The host's file cache is warm: emptying it needs root."""
import ctypes, json, os, pathlib, platform, random, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOP / "bench"))
from developer_tasks import task, TOOLS

BB = str(TOP / "build/bloodbox")
MSB = os.environ.get("MSB")
OUT = sys.argv[1]
BLOCKS, TRIALS = (int(v) for v in (*sys.argv[2:4], *("3", "10")[len(sys.argv[2:4]):]))
now, rng = time.perf_counter, random.Random(20)
libc = ctypes.CDLL(None)


def footprint(pid):
    b = (ctypes.c_uint64 * 64)()
    assert libc.proc_pid_rusage(pid, 4, b) == 0
    return b[2 + 7] / 2**20  # rusage_info_v4: 16 bytes uuid, then ri_phys_footprint as the eighth counter


class Blood:
    def __init__(self, image, start):
        o = {"cold": [], "snapshot": ["--snapshot"], "warmed": ["--from", NAME]}[start]
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1, stderr=-1)

    def call(self, op, **k):
        self.p.stdin.write(json.dumps({"op": op, **k}).encode() + b"\n"); self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline())
        assert r["ok"], r
        return r

    def sh(self, cmd):
        r = self.call("exec", cmd=cmd, timeout_ms=20000, limit=16384)
        assert (r["code"], r["stderr"], r["timed_out"], r["stdout_truncated"]) == (0, "", False, False), (cmd, r)
        return r["stdout"]

    def memory(self): return footprint(self.p.pid)

    def close(self):
        self.p.stdin.close(); code = self.p.wait(20)
        assert (code, self.p.stdout.read(), self.p.stderr.read()) == (0, b"", b"")


class Micro:
    """Driven through its command line, a new client process for every command."""
    n = 0

    def out(self, *a):
        r = subprocess.run([MSB, *a], capture_output=True, text=True, timeout=120)
        assert (r.returncode, r.stderr) == (0, ""), (a, r)
        return r.stdout

    def __init__(self, image, start):
        Micro.n += 1; self.name = f"dev{os.getpid()}x{Micro.n}"
        self.out("create", "--no-net", "-c", "1", "-m", "256M", "-u", "1000", "--pull", "never", "-q", "-n", self.name, image)

    def sh(self, cmd): return self.out("exec", self.name, "--", "/bin/sh", "-c", cmd)

    def memory(self):
        pids = subprocess.run(["pgrep", "-f", self.name], capture_output=True, text=True).stdout.split()
        return sum(footprint(int(p)) for p in pids)

    def close(self): self.out("rm", "-f", "-q", self.name)


def check(vm, steps):
    for cmd, want in steps:
        got = vm.sh(cmd)
        assert got == want, (cmd, got, want)


def state(vm): return vm.sh("cd /tmp && sha256sum test* && stat -c '%n %s %y %z %i' test* && ls -a")  # the second task writes equal files: only their times differ


def trial(image, start, index, add, idle):
    first, second, third = (task(image, index * 3 + i) for i in range(3))
    t0 = now(); vm = (Micro if start == "microsandbox" else Blood)(image, start)
    check(vm, first.steps[:1]); add("first_result", now() - t0)
    check(vm, first.steps[1:]); add("five_steps", now() - t0)
    for _ in range(5): t = now(); check(vm, first.steps[4:]); add("warm_command", now() - t)
    add("footprint_mib", vm.memory() / 1e3)
    digest, uid, kernel = vm.sh(first.probe).split("|")
    assert uid == "1000" and len(digest) == 64, (uid, digest)
    tools.setdefault(image, {}).setdefault(digest, set()).add(kernel)
    if start != "microsandbox":
        before = state(vm)
        t = now(); vm.call("mark"); add("mark", now() - t)
        t = now(); check(vm, second.steps); add("warm_five_steps", now() - t)
        assert state(vm) != before
        t = now(); vm.call("rewind"); add("rewind", now() - t)
        assert state(vm) == before; check(vm, first.steps[4:])
        vm.call("unmark")
        t = now(); r = vm.call("exec_many", commands=[{"cmd": c} for c, _ in third.steps], atomic=False, timeout_ms=20000); add("warm_five_steps_grouped", now() - t)
        assert [(x["stdout"], x["stderr"], x["code"]) for x in r["results"]] == [(want, "", 0) for _, want in third.steps], r
    else: t = now(); check(vm, second.steps); add("warm_five_steps", now() - t)
    if idle: time.sleep(2.5); add("idle_footprint_mib", vm.memory() / 1e3)
    t = now(); vm.close(); add("teardown", now() - t)


def prepare(image):
    """What the two faster ways to start cost once, and how much they store."""
    r = {}
    t = now(); subprocess.run([BB, "snapshot", image], check=True, capture_output=True); r["snapshot_ms"] = round((now() - t) * 1e3, 1)
    t = now(); vm = Blood(image, "snapshot"); check(vm, task(image, 9999).steps); vm.sh("rm /tmp/test*"); vm.call("snapshot", name=NAME); vm.close(); r["warmed_ms"] = round((now() - t) * 1e3, 1)
    size = lambda d: round(sum(f.stat().st_blocks * 512 for f in d.rglob("*") if f.is_file()) / 2**20, 1)
    r["warmed_mib"] = size(TOP / "build/checkpoints" / image / NAME)
    r["image_mib"] = round((TOP / f"build/images/{image}.img").stat().st_blocks / 2048, 1)
    return r


def summary(values):
    v = sorted(values); at = lambda q: round(v[min(len(v) - 1, len(v) * q // 100)], 2)
    return {"n": len(v), "p50": at(50), "p95": at(95), "min": round(v[0], 2), "max": round(v[-1], 2)}


NAME, tools, raw, setup = f"developer{os.getpid()}", {}, {}, {}
images = [i for i in TOOLS if (TOP / f"build/images/{i}.img").exists()]
assert images, "run scripts/setup-dev.sh first"
starts = ["cold", "snapshot", "warmed"] + (["microsandbox"] if MSB else [])
if MSB: assert os.environ.get("MSB_HOME"), "set an isolated MSB_HOME"
try:
    for i in images:
        setup[i] = prepare(i)
        if MSB:  # its first sandbox of an image also prepares caches
            t = now(); vm = Micro(i, ""); check(vm, task(i, 9998).steps); setup[i]["microsandbox_first_task_ms"] = round((now() - t) * 1e3, 1); vm.close()
    if MSB:
        for _ in range(15): t = now(); Micro.out(None, "--version"); setup.setdefault("microsandbox_client_start_ms", []).append((now() - t) * 1e3)
        setup["microsandbox_client_start_ms"] = round(sorted(setup["microsandbox_client_start_ms"])[7], 2)
    index = 0
    for block in range(BLOCKS):
        for n in range(TRIALS):
            for image, start in rng.sample([(i, s) for i in images for s in starts], len(images) * len(starts)):
                index += 1; cell = raw.setdefault(image, {}).setdefault(start, {})
                trial(image, start, index, lambda k, v: cell.setdefault(k, [[] for _ in range(BLOCKS)])[block].append(v * 1e3), n == 0)
finally:
    for i in images: subprocess.run([BB, "delete", i, NAME], capture_output=True)
for i, d in tools.items(): assert len(d) == 1, (i, "different toolchains", d)  # the same binary in every VM and product
result = {"host": {"cpu": subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip(), "macos": platform.mac_ver()[0]},
          "versions": {"bloodbox": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), **({"microsandbox": subprocess.run([MSB, "--version"], capture_output=True, text=True).stdout.strip()} if MSB else {})},
          "unit": "ms, or MiB where named", "blocks": BLOCKS, "trials_per_block": TRIALS, "setup": setup,
          "toolchain_sha256_and_kernels": {i: {k: sorted(v) for k, v in d.items()} for i, d in tools.items()},
          "results": {i: {s: {k: {**summary(sum(b, [])), "p50_per_block": [round(sorted(x)[len(x) // 2], 2) for x in b]} for k, b in c.items()} for s, c in r.items()} for i, r in raw.items()}}
pathlib.Path(OUT).write_text(json.dumps(result, indent=1) + "\n")
print(json.dumps(setup))
for i, r in result["results"].items():
    for s, c in r.items(): print(f"{i:7} {s:13}", " ".join(f"{k}={v['p50']}/{v['p95']}" for k, v in c.items()))
