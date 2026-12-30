#!/usr/bin/env python3
"""What background jobs cost: python3 -I bench/jobs.py [OUT.json]
Milliseconds as seen by the client, next to the same work with exec and with live processes. CPU and memory are those of the VMM process, in which the guest runs."""
import array, ctypes, json, os, pathlib, random, socket, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
now, R = time.perf_counter, {}
lib, tb = ctypes.CDLL("/usr/lib/libproc.dylib"), (ctypes.c_uint32 * 2)(); ctypes.CDLL(None).mach_timebase_info(tb)


class VM:
    def __init__(self, image, *opts, fds=()):
        self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *(["--docker"] if image == "docker" else []), *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()]); end.close()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"], (op, kw, r); return r
    def template(self): self("template"); return list(array.array("i", b"".join(c[2] for c in self.sock.recvmsg(16, socket.CMSG_SPACE(64))[1])))
    def cpu(self): b = (ctypes.c_uint64 * 64)(); assert not lib.proc_pid_rusage(self.p.pid, 2, b); return (b[2] + b[3]) * tb[0] / tb[1] / 1e6
    def close(self): self.p.stdin.close(); self.p.wait(); self.p.stdout.close(); self.sock.close()


def times(f, n=300):
    for _ in range(5): f()
    x = []
    for _ in range(n): t = now(); f(); x.append((now() - t) * 1e3)
    x.sort(); return {"n": n, "p50": round(x[n // 2], 3), "p95": round(x[int(n * .95)], 3)}


def calls(name, image, *opts):
    r = R[name] = {}; vm = VM(image, *opts)
    def job(slot=1): vm("job_start", slot=slot, cmd="true"); vm("job_poll", slot=slot, wait_ms=5000); vm("job_stop", slot=slot)
    def proc(): vm("process_start", process=1, cmd="true"); vm("process_io", process=1, wait_ms=5000); vm("process_close", process=1)
    r["exec of true, no job"] = times(lambda: vm("exec", cmd="true")); r["start, wait for, stop: job of true"] = times(job); r["the same as a live process"] = times(proc); r["exec of true after that, no job"] = times(lambda: vm("exec", cmd="true"))
    vm("job_start", slot=8, cmd="sleep 100000"); r["exec of true next to an idle job"] = times(lambda: vm("exec", cmd="true")); r["start of a job next to it"] = times(lambda: (vm("job_start", slot=1, cmd="sleep 100"), None)[1] or vm("job_stop", slot=1))
    r["job_poll of an idle job"] = times(lambda: vm("job_poll", slot=8)); r["jobs"] = times(lambda: vm("jobs")); r["job_pause and job_resume"] = times(lambda: (vm("job_pause", slot=8), vm("job_resume", slot=8)), 100)
    vm("job_start", slot=7, cmd="yes"); r["job_poll of 64 KiB from one that floods"] = times(lambda: vm("job_poll", slot=7, limit=65536), 100); r["job_poll of 16 KiB from it"] = times(lambda: vm("job_poll", slot=7), 100); r["exec of true next to it"] = times(lambda: vm("exec", cmd="true"), 200)
    a, t = vm("job_poll", slot=7, limit=1)["stdout_total_bytes"], now(); vm("advance", timeout_ms=1000); r["MiB/s that it writes, with nobody reading"] = round((vm("job_poll", slot=7, limit=1)["stdout_total_bytes"] - a) / (now() - t) / 2**20); vm("job_stop", slot=7)
    def wave(k): [vm("job_start", slot=i, cmd="sleep 0.02; echo x") for i in range(1, k + 1)]; [(vm("job_poll", slot=i, wait_ms=5000), vm("job_stop", slot=i)) for i in range(1, k + 1)]
    vm("job_stop", slot=8); r["8 jobs of 20 ms together"] = times(lambda: wave(8), 40); r["the same 8 one after another with exec"] = times(lambda: [vm("exec", cmd="sleep 0.02; echo x") for _ in range(8)], 20)
    vm("job_start", slot=1, cmd="i=0; while :; do i=$((i+1)); echo $i; sleep 0.01; done"); vm("exec", cmd="sleep 0.1")
    def back(): t = vm("savepoint")["ticket"]; vm("job_poll", slot=1); vm("rollback", ticket=t)
    r["savepoint, poll, rollback with a running job"] = times(back, 100); fds = vm.template()
    def branch(): b = VM(image, fds=fds); b("job_poll", slot=1); b.close()
    r["branch with a running job, up to its first poll, and end"] = times(branch, 20); [os.close(f) for f in fds]; vm.close()


def idle(n=6):
    """CPU over 5 s and memory of VMs that wait, with and without an idle job."""
    ways = {"no job": [], "one job that sleeps": ["sleep 100000"], "eight": ["sleep 100000"] * 8, "eight whose 128 KiB of output are full": ["head -c 300000 /dev/zero; head -c 300000 /dev/zero >&2; sleep 100000"] * 8}; r = R["idle VM, alpine from its snapshot, 1 vCPU"] = {}
    vms = {w: [VM("alpine", "--snapshot") for _ in range(n)] for w in ways}
    for w, cmds in ways.items():
        for vm in vms[w]: [vm("job_start", slot=i + 1, cmd=c) for i, c in enumerate(cmds)]; vm("exec", cmd="sleep 0.1")
    time.sleep(5); a = {w: [v.cpu() for v in vs] for w, vs in vms.items()}; time.sleep(5)
    for w, vs in vms.items(): r[w] = {"CPU, ms per s": round(statistics.median((v.cpu() - x) / 5 for v, x in zip(vs, a[w])), 3)}
    for w, vs in vms.items(): r[w]["MiB charged"] = round(statistics.median(v("info")["host_footprint_bytes"] for v in vs) / 2**20, 2); [v.close() for v in vs]


def main():
    R.update({"date": time.strftime("%Y-%m-%d"), "bloodbox": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1)})
    calls("alpine, 1 vCPU, ms", "alpine"); calls("ubuntu, 4 vCPUs, 1 GiB, ms", "ubuntu", "--cpus", "4", "--mem", "1024"); idle()
    if (TOP / "build/snapshots/docker").exists():
        vm = VM("docker", "--cpus", "4", "--mem", "2048"); r = R["docker run --rm alpine true, 4 vCPUs, 2 GiB, ms"] = {}; run = "docker run --rm --network none alpine true"
        def wave(): [vm("job_start", slot=i, cmd=run) for i in range(1, 9)]; [(vm("job_poll", slot=i, wait_ms=60000), vm("job_stop", slot=i)) for i in range(1, 9)]
        r["with exec"] = times(lambda: vm("exec", cmd=run), 20); r["8 as jobs together"] = times(wave, 10); vm.close()
    print(json.dumps(R, indent=1))
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text(json.dumps(R, indent=1) + "\n")


main()
