#!/usr/bin/env python3
"""Templates and trials against what they replace: python3 -I bench/templates.py OUT.json OLD_BINARY [trials] [templates] [memory]
Each part takes about a minute or less and replaces its own results in OUT.json. Alternatives take turns in random order in the same VMs, and every answer is checked. OLD_BINARY (0.6.0) shows whether ordinary use has changed.
Memory is the change of the whole system divided by the number of VMs, not a figure of one process: shared pages count once."""
import array, collections, json, os, pathlib, random, re, socket, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
NEW, OLD, OUT = str(TOP / "build/bloodbox"), sys.argv[2], sys.argv[1]
now, rng, result = time.perf_counter, random.Random(4), {"unit": "ms unless named otherwise", "load_average": round(os.getloadavg()[0], 1)}


class VM:
    def __init__(self, image, *opts, fds=(), binary=NEW, channel=True):
        env, give = dict(os.environ), list(fds)
        if channel: self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); env["BLOODBOX_TEMPLATE_CHAN_FD"] = str(end.fileno()); give.append(end.fileno())
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([binary, "serve", "--checkpoints", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, pass_fds=give); self.channel = channel
        if channel: end.close()

    def __call__(self, op, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"], (op, r); return r

    def template(self): self("template"); return list(array.array("i", self.sock.recvmsg(8, socket.CMSG_SPACE(28))[1][0][2]))
    def close(self): self.p.stdin.close(); self.p.wait(); self.p.stdout.close(); self.channel and self.sock.close()


def shut(fds): [os.close(fd) for fd in fds]
def out(vm, cmd, want, op="exec", **kw): r = vm(op, cmd=cmd, **kw); assert (r["code"], r["stdout"]) == (0, want), r
def stats(v): v = sorted(v); return {"n": len(v), "p50": round(statistics.median(v), 2), "p95": round(v[len(v) * 95 // 100], 2)}
def rows(name, times): result[name] = {k: stats(v[2:]) for k, v in times.items()}; print(name, {k: (v["p50"], v["p95"]) for k, v in result[name].items()}, flush=True)


def making(image, dirty, disk, turns, *opts):
    vm, snap, times = VM(image, *opts), f"bench-{os.getpid()}", collections.defaultdict(list)
    out(vm, f"head -c {dirty << 20} /dev/urandom > /tmp/d; head -c {disk << 20} /dev/urandom > d; sync; echo ok > f; cat f", "ok\n")
    def start(**kw): v = VM(image, *kw.pop("opts", ()), **kw); out(v, "cat f", "ok\n"); return v
    for _ in range(turns):
        def template():
            t = now(); fds = vm.template(); times["make a template"].append(now() - t); a = now(); b = start(fds=fds); z = now(); times["branch from a template"].append(z - a); times["fork: template, branch, first result"].append(z - t)
            a = now(); b("rewind"); times["rewind to the template"].append(now() - a); b.close(); t = now(); v = [start(fds=fds) for _ in range(8)]; times["8 more branches one by one"].append(now() - t); [x.close() for x in v]; shut(fds)
        def snapshot():
            t = now(); vm("snapshot", name=snap); times["make a named snapshot"].append(now() - t); a = now(); b = start(opts=("--from", snap)); z = now(); vm("delete", name=snap); times["branch from a named snapshot"].append(z - a); times["fork: named snapshot, branch, first result, delete"].append(now() - t); b.close()
        for f in rng.sample([template, snapshot], 2): f()
    vm.close(); rows(f"{image} {' '.join(opts)} | {dirty} MiB more in memory, {disk} MiB more on disk", {k: [x * 1000 for x in v] for k, v in times.items()})


def trying(image, *opts):
    vm, times = VM(image, *opts), collections.defaultdict(list); vm("write", path="f", content="old"); vm("mark")
    cmd = "cat f; echo new > f; cat f"; want = "oldnew\n"
    def separate(): vm("mark", name="own"); out(vm, cmd, want); vm("rewind", name="own"); vm("unmark", name="own")
    def reuse(): out(vm, cmd, want); vm("rewind")
    def group(): r = vm("exec_many", commands=[{"cmd": cmd}], dry_run=True); assert r["results"][0]["stdout"] == want
    ways = {"trial": lambda: out(vm, cmd, want, "trial", language="exec"), "mark, exec, rewind, unmark": separate, "exec_many with dry_run": group,
            "trial to_mark": lambda: out(vm, cmd, want, "trial", language="exec", to_mark=True), "exec, rewind": reuse, "the command alone, not undone": lambda: out(vm, "cat f; echo new > /dev/null; echo new", want)}
    for _ in range(82):
        for k in rng.sample(list(ways), len(ways)):
            for _ in range(5): t = now(); ways[k](); times[k].append((now() - t) * 1000)
    assert vm("read", path="f")["content"] == "old"; vm.close(); rows(f"{image} {' '.join(opts)} | one command, undone", times)


def ordinary():
    for image in ("alpine", "ubuntu"):
        vms = {"0.6.0": VM(image, "--snapshot", binary=OLD, channel=False), "0.7.0": VM(image, "--snapshot", channel=False)}; times = collections.defaultdict(list)
        for _ in range(42):
            for k in rng.sample(list(vms), 2):
                for _ in range(20): t = now(); out(vms[k], "printf ready", "ready"); times[k].append((now() - t) * 1000)
        [v.close() for v in vms.values()]; rows(f"{image} | ordinary command", times)
        times = collections.defaultdict(list)
        for _ in range(42):
            for k, binary in rng.sample([("0.6.0", OLD), ("0.7.0", NEW)], 2): t = now(); v = VM(image, binary=binary, channel=False); out(v, "printf ready", "ready"); times[k].append((now() - t) * 1000); v.close()
        rows(f"{image} | cold VM to first result", times)


def pages():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; size = int(re.search(r"page size of (\d+)", o)[1]) / 2**20; g = lambda k: size * int(re.search(k + r":\s+(\d+)", o)[1])
    return g("Anonymous pages") + g("Pages wired down") + g("Pages occupied by compressor"), g("File-backed pages")


def density(rounds=5, count=12, mib=96):
    """Each VM can use the same 96 MiB, prepared once in the template or by each for itself, reads all of it and writes 4 MiB of its own."""
    prepare = f"yes 'some line of a data set' | head -c {mib << 20} > /tmp/set"; read = "cksum < /tmp/set"
    first = VM("alpine"); out(first, prepare, ""); want = first("exec", cmd=read)["stdout"]; fds = first.template(); times = collections.defaultdict(list)
    for _ in range(rounds):
        for way in rng.sample(["branches of a template", "prepared one by one"], 2):
            time.sleep(1); a0, f0 = pages(); vms = []; t = now()
            for i in range(count):
                v = VM("alpine", fds=fds) if way.startswith("b") else VM("alpine"); vms.append(v)
                if way.startswith("p"): out(v, prepare, "")
                out(v, read, want); out(v, "dd if=/dev/zero of=/tmp/own bs=1048576 count=4 2>/dev/null", "")
            took = now() - t; time.sleep(1); a1, f1 = pages(); own = [v("info")["host_footprint_bytes"] / 2**20 for v in vms]; [v.close() for v in vms]
            for k, x in (("private", (a1 - a0) / count), ("file cache", (f1 - f0) / count), ("footprint of the process", statistics.median(own)), ("seconds for all", took)): times[way, k].append(x)
    first.close(); shut(fds)
    result[f"MiB per VM, {count} VMs that share {mib} MiB"] = r = {w: {k: {"p50": round(statistics.median(v), 1), "min": round(min(v), 1), "max": round(max(v), 1)} for (x, k), v in times.items() if x == w} for w in ("branches of a template", "prepared one by one")}
    for w, x in r.items(): print(w, {k: tuple(v.values()) for k, v in x.items()}, flush=True)


want = sys.argv[3:] or ["trials", "templates", "memory"]
if "trials" in want: ordinary(); trying("alpine"); trying("ubuntu"); trying("ubuntu", "--cpus", "4")
if "templates" in want: making("alpine", 0, 0, 17); making("ubuntu", 0, 0, 17); making("ubuntu", 0, 0, 12, "--cpus", "4"); making("alpine", 64, 0, 12); making("alpine", 0, 64, 12)
if "memory" in want: density()
path = pathlib.Path(OUT); path.write_text(json.dumps({**(json.loads(path.read_text()) if path.exists() else {}), **result}, indent=1) + "\n")
