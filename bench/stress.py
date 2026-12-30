#!/usr/bin/env python3
"""Exercise real Linux guests and check their results. Never run loads on the host."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import re
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box, Volume

# All commands below run in the VM. duration is per phase, not per worker.
STRESSORS = {
    "cpu_vm": "--cpu {cpus} --cpu-method matrixprod --vm 2 --vm-bytes 256M --vm-keep",
    "processes": "--fork 2 --fork-max 4 --switch 2 --pipe 2 --futex 2 --pthread 1 --pthread-max 8",
    "memory": "--mmap 2 --mmap-bytes 64M --memcpy 2 --memfd 1 --memfd-bytes 32M",
    "filesystem": "--hdd 2 --hdd-bytes 16M --hdd-opts wr-seq,rd-seq --dentry 1 --dentry-order stride --dentry-ops 20000",
    "ipc": "--splice 1 --epoll 1 --eventfd 1 --sem 1 --sem-procs 2",
    "signals": "--sigq 1 --wait 1",
    "clone": "--clone 1 --clone-max 8 --vfork 1 --vfork-max 4",
    "process_mix": "--clone 1 --clone-max 8 --vfork 1 --vfork-max 4 --sigq 1 --wait 1",
    "timers": "--timer 1 --timerfd 1 --lockofd 2 --sock 1",
}
# Real commits from independent writers sharing a WAL. A held connection prevents
# automatic checkpointing on last close until the count and integrity checks.
SQL = """
import concurrent.futures as cf, json, sqlite3, sys
workers, transactions = map(int, sys.argv[1:])
def connect():
    return sqlite3.connect("database",timeout=30)
control = connect()
assert control.execute("pragma journal_mode=wal").fetchone()[0] == "wal"
control.execute("create table rows (worker int, seq int, value text, primary key(worker,seq))")
def run(i):
    db = connect()
    for seq in range(transactions):
        with db:
            db.execute("insert into rows values (?,?,?)", (i,seq,str(i*1000000+seq)))
    db.close()
with cf.ThreadPoolExecutor(workers) as pool:
    list(pool.map(run, range(workers)))
count, total = control.execute("select count(*),sum(seq) from rows").fetchone()
assert count == workers*transactions and total == workers*transactions*(transactions-1)//2
assert not control.execute("select 1 from rows where value != cast(worker*1000000+seq as text)").fetchone()
assert control.execute("pragma integrity_check").fetchall() == [("ok",)]
print(json.dumps(dict(writers=workers, commits=count, checksum=total, integrity="ok")))
control.close()
"""


def check(condition, message):
    if not condition:
        raise RuntimeError(str(message))


def run(vm, command, **options):
    r = vm.exec(command, limit=262144, timeout_ms=120000, **options)
    check(r["ok"] and not r["timed_out"] and not r["stdout_truncated"]
          and not r["stderr_truncated"], (command, r))
    return r["stdout"] + r["stderr"]


def memory_check(vm):
    """Catching a killed and restarted worker requires the kernel's own count."""
    data = run(vm, "grep '^oom_kill ' /proc/vmstat && grep '^MemAvailable:' /proc/meminfo")
    kills, free = data.splitlines()
    result = dict(oom_kill=int(kills.split()[1]), available_kib=int(free.split()[1]))
    check(result["oom_kill"] == 0, f"guest out-of-memory kill: {result}")
    return result


def stress_cmd(vm, profile, seconds):
    args = STRESSORS[profile].format(cpus=vm.cpus).split()
    return ["stress-ng", *args, "--timeout", str(seconds), "--verify", "--metrics-brief"]


def stress_ng(vm, profile, seconds):
    start = time.monotonic()
    output = run(vm, stress_cmd(vm, profile, seconds))
    return stress_result(output, seconds, time.monotonic() - start)


def stress_result(output, seconds, elapsed):
    # stress-ng can exit zero and report "passed" on premature termination.
    # Validate both the host interval and the guest's account of the run.
    completed = re.search(r"successful run completed in (?:(\d+) min[s]?\s*)?([0-9.]+) secs?", output)
    check(completed and "finished prematurely" not in output and "stress-ng: warn:" not in output, output)
    duration = int(completed[1] or "0") * 60 + float(completed[2])
    check(min(duration, elapsed) >= seconds - 0.1, (duration, elapsed, seconds, output))
    for status in ("skipped", "failed", "metrics untrustworthy"):
        check(re.search(rf"{status}: 0\s*$", output, re.M), output)
    check("successful run completed" in output and "stress-ng: error:" not in output
          and "stress-ng: fail:" not in output, output)
    passed = re.search(r"passed: (\d+): (.+)", output)
    workers = re.search(r"dispatching hogs: (.+)", output)
    check(workers and passed, output)
    expected = {k: int(n) for n, k in re.findall(r"(\d+) ([\w-]+)", workers[1])}
    actual = {k: int(n) for k,n in re.findall(r"([\w-]+) \((\d+)\)", passed[2])}
    check(actual == expected and sum(actual.values()) == int(passed[1]) > 0, output)
    metrics = {k: int(v) for k, v in re.findall(r"metrc:\s*\[\d+\]\s+([\w-]+)\s+(\d+)\s", output)}
    check(metrics.keys() == actual.keys() and all(metrics.values()), output)
    return dict(passed=int(passed[1]), workers=passed[2], bogo_ops=metrics, log=output,
                requested_seconds=seconds, guest_seconds=duration, host_seconds=elapsed)


# Verify ordered socket traffic without a timeout racing the sender and reader.
# One end closes its write side only after the last complete record. The
# receiver checks every byte, observes EOF, then acknowledges the exact count.
STREAM_PAIRS = r"""
import concurrent.futures as cf, json, socket, struct, sys, time
seconds, workers = map(int, sys.argv[1:])
pieces = [bytes((i+j)%256 for j in range(4096-8)) for i in range(31)]
def exact(s, n):
    part = bytearray()
    while len(part) < n:
        chunk = s.recv(n-len(part))
        if not chunk: raise RuntimeError("short frame")
        part.extend(chunk)
    return bytes(part)
def frame(i):
    return struct.pack("!Q", i) + pieces[i%len(pieces)]
def reader(s):
    with s:
        i = 0
        while True:
            first = s.recv(4096)
            if not first: break
            block = first + exact(s, 4096-len(first))
            if block != frame(i): raise RuntimeError(f"mismatch at {i}")
            i += 1
        s.sendall(struct.pack("!Q", i))
        s.shutdown(socket.SHUT_WR)
        return i
def writer(s):
    with s:
        start = time.monotonic()
        i = 0
        while time.monotonic()-start < seconds:
            s.sendall(frame(i))
            i += 1
        s.shutdown(socket.SHUT_WR)
        count = struct.unpack("!Q",exact(s,8))[0]
        if i != count or s.recv(1) or not i: raise RuntimeError("invalid acknowledgment")
        return i
pairs = [socket.socketpair() for _ in range(workers)]
with cf.ThreadPoolExecutor(2*workers) as pool:
    sinks = [pool.submit(reader, a) for a,b in pairs]
    sources = [pool.submit(writer, b) for a,b in pairs]
    counts = [f.result() for f in sources]
    if counts != [f.result() for f in sinks]: raise RuntimeError("record totals disagree")
print(json.dumps(dict(records=counts, verified_bytes=sum(counts)*4096)))
"""


def socket_pairs(vm, seconds):
    # First run stress-ng to an exact number of writes. Both processes
    # receive the same termination signal in timed mode, which can reset a
    # socket with a write in flight. Preserve that experiment separately in
    # ipc_diagnostic.py, and reject every warning or failure here as well.
    count = 32768 * max(1, seconds // 3)
    cmd = ["stress-ng", "--sockpair", "1", "--sockpair-ops", str(count),
           "--timeout", "90", "--verify", "--metrics-brief"]
    start = time.monotonic()
    out = run(vm, cmd)
    ops = stress_result(out, 0, time.monotonic() - start)
    check(ops["bogo_ops"].get("sockpair") == count, out)
    workers = min(4, vm.cpus)
    start = time.monotonic()
    stream = json.loads(run(vm, ["python3", "-c", STREAM_PAIRS, str(seconds), str(workers)]))
    elapsed = time.monotonic() - start
    check(elapsed >= seconds - 0.1 and len(stream["records"]) == workers
          and min(stream["records"]) > 0 and sum(stream["records"])*4096 == stream["verified_bytes"], stream)
    return dict(passed=ops["passed"], fixed_writes=count, stress=ops, streams=stream,
                stream_seconds=elapsed, requested_seconds=seconds)


def parallel_stress(vm, seconds):
    # Keep both groups under load concurrently. Each has its own supervisor,
    # termination signals, duration, worker counts and verified results.
    start = time.monotonic()
    with vm.start_job(stress_cmd(vm, "clone", seconds)) as worker:
        signals = stress_ng(vm, "signals", seconds)
        r = worker.wait(10000, limit=65536)
        elapsed = time.monotonic() - start
        check(r["ok"] and not r["stdout_truncated"] and not r["stderr_truncated"], r)
        clone = stress_result(r["stdout"] + r["stderr"], seconds, elapsed)
    check(elapsed < seconds + 5, f"process groups did not overlap: {elapsed}s")
    return dict(signals=signals, clone=clone, passed=signals["passed"] + clone["passed"])


def fio(vm, jobs=4, mib=32, *, disk=False):
    # Separate files for each worker. fio reads the same byte count back and
    # verifies per-block CRC32C before successful exit.
    cmd = ["fio", "--name=guest", f"--numjobs={jobs}", f"--size={mib}M", "--rw=randwrite",
           "--ioengine=psync", "--verify=crc32c", "--bs=4k", f"--direct={int(disk)}", "--do_verify=1",
           "--verify_fatal=1", "--output-format=json"]
    if disk:
        cmd += ["--directory=/data", "--end_fsync=1"]
    data = json.loads(run(vm, cmd))
    results = [dict(error=j["error"], read=j["read"]["io_bytes"], written=j["write"]["io_bytes"])
               for j in data["jobs"]]
    check(len(results) == jobs and all(item == dict(error=0, read=mib << 20, written=mib << 20)
                                      for item in results), results)
    return dict(argv=cmd, jobs=results)


def sysbench(vm, test, seconds):
    args = ["sysbench", test, f"--threads={max(2, vm.cpus * 2)}"]
    if test == "memory":
        args += ["--memory-total-size=4G", "--memory-block-size=1M", "--memory-scope=local"]
    else:
        args += [f"--time={seconds}", "--thread-yields=10"]
    output = run(vm, [*args, "run"])
    count = re.search(r"total number of events:\s+(\d+)", output)
    check(count and int(count[1]) > 0 and "FATAL" not in output, output)
    if test == "memory":
        check(int(count[1]) == 4096, output)
    return dict(events=int(count[1]), log=output)


def database(vm, transactions=500, workers=8, *, disk=False):
    argv = ["python3", "-B", "-", str(workers), str(transactions)]
    if disk:
        argv = ["sh", "-c", 'cd /data && exec "$@"', "db", *argv]
    result = json.loads(run(vm, argv, stdin=SQL))
    check(result["commits"] == transactions * workers and result["integrity"] == "ok", result)
    return result


def storage(cpus, mib=256, transactions=500, kernel=None):
    """Direct I/O in a guest, immutable volume publication and two independent restores."""
    origin = Volume.create("fio-" + uuid.uuid4().hex, max(mib * 2, 128))
    with ExitStack() as cleanup:
        cleanup.callback(origin.delete)
        name = "saved-" + uuid.uuid4().hex
        with Box("stress", memory=512, cpus=cpus, kernel=kernel, volume=origin) as vm:
            check(run(vm, "stat -f -c %T /data").strip() == "ext2/ext3", "missing ext4 filesystem")
            io = fio(vm, mib=mib // 4, disk=True)
            sql = database(vm, transactions=transactions, disk=True)
            manifest = run(vm, "cd /data && sha256sum guest.* database")
            check(len(manifest.splitlines()) == 5, manifest)
            saved = vm.save_volume(name)
            cleanup.callback(Volume(name).delete)
            run(vm, "rm /data/guest.* /data/database")
            counters = [memory_check(vm)]
        # The source boot and all its RAM are gone. Verify the disk from
        # independent VMs, with a mutation between the two verifications.
        check_data = ("cd /data && sha256sum --status -c - && "
                      "sqlite3 database 'PRAGMA integrity_check; SELECT COUNT(*) FROM rows;'")
        for i in range(2):
            with Box("stress", memory=512, cpus=cpus, kernel=kernel, volume=name) as vm:
                check(run(vm, check_data, stdin=manifest) == f"ok\n{sql['commits']}\n",
                      f"bad filesystem restore {i}")
                run(vm, "rm /data/guest.* /data/database")
                counters.append(memory_check(vm))
        return dict(fio=io, sqlite=sql, manifest=manifest, reflink=saved["reflink"],
                    restores=2, memory=counters)


def persistence(vm, cycles):
    """Check all bytes of the earlier fio jobs and the committed database."""
    manifest = run(vm, "sha256sum guest.* database")
    check(len(manifest.splitlines()) == 5, manifest)
    vm.write("manifest", manifest)
    verify = "sha256sum --status -c manifest && sqlite3 database 'PRAGMA integrity_check;'"
    check(run(vm, verify) == "ok\n", "bad checkpoint input")
    if not vm.kernel:
        vm.trim()
    name = "stress-" + uuid.uuid4().hex
    start = time.perf_counter_ns()
    vm.snapshot(name)
    save_us = (time.perf_counter_ns() - start) // 1000
    try:
        vm.mark()
        for i in range(cycles):
            run(vm, "dd if=/dev/zero of=guest.0.0 bs=1M count=32 status=none && "
                    "sqlite3 database 'DELETE FROM rows;' && rm -f guest.1.0")
            vm.rewind()
            check(run(vm, verify) == "ok\n", f"bad rewind {i}")
        vm.unmark()
        with vm.fork() as child:
            check(run(child, verify) == "ok\n", "bad branch")
            run(child, "rm guest.* database")
        check(run(vm, verify) == "ok\n", "mutated parent")
        run(vm, "rm guest.* database")
        start = time.perf_counter_ns()
        vm.restore(name)
        restore_us = (time.perf_counter_ns() - start) // 1000
        check(run(vm, verify) == "ok\n", "bad disk restore")
    finally:
        vm.checked("delete", name=name)
    return dict(manifest=manifest, rewinds=cycles, branches=1, save_us=save_us,
                restore_before_first_call_us=restore_us)


def overload(vm):
    """Expected failures under enforced guest limits, followed by recovery."""
    vm.write("sentinel", "intact")
    r = vm.exec("dd if=/dev/zero of=full bs=1M count=1024", timeout_ms=30000)
    check(not r["ok"] and "No space left on device" in r["stderr"], r)
    run(vm, "rm full")
    check(vm.read("sentinel") == "intact", "file lost")
    for cmd in ("yes | cat", "sleep 20 & wait", "yes x >&2"):
        # Give the output producers time to fault in after a large restore.
        # Sleep exercises a short deadline independently of stream setup.
        r = vm.exec(cmd, limit=128, timeout_ms=1000 if "yes" in cmd else 100)
        check(r["timed_out"] and r["code"] == 124, r)
        if "yes" in cmd:
            check(r["stdout_truncated"] or r["stderr_truncated"], r)
    check(run(vm, "printf ok") == "ok", "timeout recovery")
    return dict(enospc_recoveries=1, timeouts_recovered=3)


def soak(count, kernel=None):
    def resources():
        path = Path(f"/proc/{vm.process.pid}")
        return dict(fds=len(list((path/"fd").iterdir())),
                    pss_kib=int(re.search(r"^Pss:\s+(\d+)", (path/"smaps_rollup").read_text(), re.M)[1]))
    with Box("alpine", kernel=kernel) as vm:
        run(vm, ":")
        vm.write("probe", "a")
        baseline = resources()
        for i in range(count):
            value = f"{i:08d}"
            results = vm.batch([dict(op="write", path="probe", data=value),
                                dict(op="read", path="probe"), dict(op="exec", argv=["cat", "probe"]),
                                dict(op="ping")])
            check(all(r["ok"] for r in results)
                  and results[1]["stdout"] == results[2]["stdout"] == value, results)
        if not vm.kernel:
            vm.trim()
        final = resources()
        check(final["fds"] == baseline["fds"], (baseline, final))
        return dict(calls=4 * count, baseline=baseline, final=final)


def rollout(count, kernel=None):
    """All VMs alive together, then concurrent per-VM jobs."""
    with Box("alpine", kernel=kernel) as parent, ExitStack() as stack:
        run(parent, ":")
        parent.write("shared", "original")
        seed = stack.enter_context(parent.template())
        def attempt(i):
            child = vms[i]
            check(child.read("shared") == "original", "bad branch")
            child.write("shared", str(i))
            value = run(child, 'test "$(cat shared)" = "$N" && cat /proc/sys/kernel/random/uuid',
                        env=dict(N=str(i))).strip()
            check(len(value) == 36, value)
            child.rewind()
            check(child.read("shared") == "original", "child reset failed")
            return value
        with ThreadPoolExecutor(max_workers=min(16, count)) as threads:
            futures = [threads.submit(seed.branch) for _ in range(count)]
            # Keep even later successful branches owned if one setup fails.
            vms = [stack.enter_context(f.result()) for f in futures
                   if f.exception() is None]
            for f in futures:
                f.result()
            results = list(threads.map(attempt, range(count)))
        check(len(set(results)) == count, "duplicate branch UUIDs")
        check(parent.read("shared") == "original", "mutation leaked")
        return dict(live_children=count, unique_uuids=len(set(results)), rewinds=count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=20, help="per timed stress group")
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4, 8])
    parser.add_argument("--kernel", help="use a named distribution kernel instead of the optimized kernels")
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--soak", type=int, default=5000, help="sets of four tools")
    parser.add_argument("--branches", type=int, default=100)
    parser.add_argument("--ext4-mib", type=int, default=256,
                        help="verified direct I/O per CPU profile, 0 to omit")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not (1 <= args.seconds <= 90 and args.cpus and all(1 <= i <= 32 for i in args.cpus)
            and 1 <= args.branches <= 256 and min(args.soak, args.cycles) >= 1
            and 0 <= args.ext4_mib <= 2048 and args.ext4_mib % 4 == 0):
        parser.error("check counts, seconds (1..90), vCPUs (1..32), branches (1..256)")
    if args.kernel is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", args.kernel):
        parser.error("invalid kernel profile name")
    if args.output is None:
        suffix = "-kernel-" + args.kernel if args.kernel else ""
        args.output = ROOT / f"bench/results/stress-ubuntu26{suffix}.json"
    details = dict(kernel=args.kernel, host=platform.release(), started_utc=datetime.now(timezone.utc).isoformat(),
                   seconds=args.seconds, stages=[], complete=False)
    artifacts = ["stress.sqfs", "alpine.sqfs", "bloodbox", "libbbchannel.so"]
    if args.kernel:
        artifacts += [f"kernels/{args.kernel}/vmlinuz", f"kernels/{args.kernel}/initrd"]
    else:
        artifacts += ["vmlinux", "vmlinux-smp", "initrd"]
        if args.ext4_mib:
            artifacts.append("vmlinux-storage")
    for artifact in artifacts:
        with (ROOT/"build"/artifact).open("rb") as f:
            details.setdefault("sha256", {})[artifact] = hashlib.file_digest(f, "sha256").hexdigest()
    args.output.parent.mkdir(exist_ok=True, parents=True)
    interim = args.output.with_suffix(".partial")
    def save():
        interim.write_text(json.dumps(details, indent=2) + "\n")
    def record(label, cpus, action, *params):
        start = time.perf_counter_ns()
        try:
            result = action(*params)
            memory = memory_check(params[0]) if isinstance(params[0], Box) else None
        except Exception as exc:
            failure = details["failure"] = dict(stage=label, cpus=cpus, error=str(exc))
            if isinstance(params[0], Box):
                try:
                    failure["diagnostic"] = run(params[0], "grep '^oom_kill ' /proc/vmstat; cat /proc/meminfo")
                except Exception as diagnostic_error:
                    failure["diagnostic_error"] = str(diagnostic_error)
            save()
            raise
        elapsed = (time.perf_counter_ns() - start) / 1e9
        details["stages"].append(dict(name=label, cpus=cpus, seconds=elapsed,
                                      result=result, memory=memory))
        save()
        print(f"{cpus} vCPUs {label:18} PASS {elapsed:.3f}s", flush=True)
    for cpus in args.cpus:
        with Box("stress", cpus=cpus, memory=1024, kernel=args.kernel) as vm:
            check(run(vm, "nproc").strip() == str(cpus), "wrong guest CPU count")
            record("guest", cpus, run, vm,
                   ". /etc/os-release && echo \"$PRETTY_NAME\" && uname -srv && stress-ng --version && "
                   "fio --version && sysbench --version && sqlite3 --version && python3 --version")
            for profile in STRESSORS:
                record(profile, cpus, stress_ng, vm, profile, args.seconds)
            record("socket_pairs", cpus, socket_pairs, vm, args.seconds)
            record("signals_and_clone", cpus, parallel_stress, vm, args.seconds)
            record("sysbench_threads", cpus, sysbench, vm, "threads", args.seconds)
            record("sysbench_memory", cpus, sysbench, vm, "memory", args.seconds)
            record("fio", cpus, fio, vm)
            record("sqlite_wal", cpus, database, vm)
            record("checkpoints", cpus, persistence, vm, args.cycles)
            record("limits", cpus, overload, vm)
        if args.ext4_mib:
            record("ext4", cpus, storage, cpus, args.ext4_mib, 500, args.kernel)
    record("parallel_branches", 1, rollout, args.branches, args.kernel)
    record("alpine_soak", 1, soak, args.soak, args.kernel)
    for artifact, expected in details["sha256"].items():
        with (ROOT/"build"/artifact).open("rb") as f:
            check(hashlib.file_digest(f, "sha256").hexdigest() == expected, f"{artifact} changed")
    details["complete"] = True
    details["finished_utc"] = datetime.now(timezone.utc).isoformat()
    save()
    interim.replace(args.output)


if __name__ == "__main__":
    main()
