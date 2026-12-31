#!/usr/bin/env python3
"""Installed, local BoxLite and SmolVM benchmarks. No daemon or remote API."""
import argparse
import asyncio
from contextlib import contextmanager
import importlib.metadata
import json
import os
from pathlib import Path
import select
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))
from workload import STEPS, replay

IMAGES = ROOT / "build/agent-images"
SMOL = ROOT / ".tools/smolvm/smolvm-1.47.1-linux-x86_64/smolvm"
READY = "printf ready"
EDIT = "printf bloodbox >/tmp/agent.txt && cat /tmp/agent.txt"
BOOT = "cat /proc/sys/kernel/random/boot_id"
IDENTITY = BOOT + "; cat /tmp/snapshot-token"
DETAILS = "uname -r; head -1 /proc/meminfo; grep '^ID=' /etc/os-release"


def require(condition, value):
    if not condition:
        raise RuntimeError(value)


def us(start):
    return (time.perf_counter_ns() - start) / 1000


def memory(pid):
    """Include the VM behind any process namespace supervisors (BoxLite)."""
    seen, pending, total = set(), [int(pid)], 0
    while pending:
        process = pending.pop()
        if process in seen:
            continue
        seen.add(process)
        folder = Path("/proc") / str(process)
        lines = (folder/"smaps_rollup").read_text().splitlines()
        total += int(next(line.split()[1] for line in lines if line.startswith("Pss:")))
        for task in (folder / "task").iterdir():
            try:
                pending.extend(int(x) for x in (task / "children").read_text().split())
            except FileNotFoundError:
                # A non-leader thread may finish while walking the children.
                if task.name == str(process):
                    raise
    require(total >= 4096, "VMM was missing from the measured process tree")
    return total, len(seen)


def boot_id(value):
    require(str(uuid.UUID(value.strip())) + "\n" == value, value)
    return value


def check_os(output, result):
    kernel, mem, distro = output.splitlines()
    require(distro.removeprefix("ID=").strip('"') == result["image"], output)
    require(mem.startswith("MemTotal:") and mem.endswith(" kB"), mem)
    result["guest_memtotal_kib"].append(int(mem.split()[1]))
    require(result.setdefault("kernel", kernel) == kernel, kernel)


def record(result, elapsed, pid):
    pss, count = memory(pid)
    result["cold_us"].append(elapsed)
    result["idle_pss_kib"].append(pss)
    result["vmm_processes"].append(count)


def sync_series(count, call, command, expected):
    samples = []
    for i in range(count + 1):
        start = time.perf_counter_ns()
        value = call(command)
        took = us(start)
        require(value == expected, value)
        if i:
            samples.append(took)
    return samples


async def boxlite_bench(args, result):
    import boxlite

    result.update(version=importlib.metadata.version("boxlite"), disk_save_us=[],
                  disk_restore_us=[], control="local Python exec_sync")
    net = boxlite.NetworkSpec(outbound=boxlite.OutboundNetworkSpec(mode="disabled"),
                              inbound=boxlite.InboundNetworkSpec(mode="disabled"))
    runtime = boxlite.Boxlite(boxlite.Options(home_dir=str(Path.home())))
    try:
        # One unmeasured box prepares the layer cache and collects warm calls.
        for i in range(args.boots + 1):
            start = time.perf_counter_ns()
            box = await runtime.create(boxlite.BoxOptions(
                rootfs_path=str(IMAGES / args.image), memory_mib=64, cpus=1,
                network=net, auto_delete=False))
            handle = box.id
            try:
                await box.start()

                async def shell(command):
                    out = await box.exec("/bin/sh", ["-c", command], timeout_secs=15, sync=True)
                    require(out.exit_code == 0 and not out.error_message and not out.stderr
                            and not out.stdout_truncated and not out.stderr_truncated, out)
                    return out.stdout

                require(await shell(READY) == "ready", "cold command")
                elapsed = us(start)
                if i == 0:
                    result["prepare_us"].append(elapsed)
                    for key, command, expected in (("exec_us", READY, "ready"),
                                                    ("edit_us", EDIT, "bloodbox")):
                        for n in range(args.calls + 1):
                            start = time.perf_counter_ns()
                            value = await shell(command)
                            took = us(start)
                            require(value == expected, value)
                            if n:
                                result[key].append(took)
                    for n in range(args.boots + 1):
                        start = time.perf_counter_ns()
                        for command, expected in STEPS:
                            value = await shell(command)
                            require(value == expected, value)
                        if n:
                            result["agent_us"].append(us(start))
                    continue

                await asyncio.sleep(.25)
                info = await box.info()
                require(info.cpus == 1 and info.memory_mib == 64 and
                        info.network.inbound.mode == info.network.outbound.mode == "disabled",
                        "unexpected BoxLite configuration")
                record(result, elapsed, info.state.pid)
                check_os(await shell(DETAILS), result)
                original = boot_id(await shell(BOOT))
                # BoxLite local snapshots are disk-only. /tmp does not survive
                # reboot. Persist and overwrite a file on the root filesystem.
                await shell("printf persisted >/root/bb-token && sync")
                start = time.perf_counter_ns()
                await box.snapshot.create(name="disk")
                result["disk_save_us"].append(us(start))
                await shell("printf later >/root/bb-token && sync")
                require(await shell("cat /root/bb-token") == "later", "no second write")
                await box.stop()
                start = time.perf_counter_ns()
                box = await runtime.get(handle)
                await box.snapshot.restore("disk")
                await box.start()
                require(await shell(READY) == "ready", "disk reboot")
                result["disk_restore_us"].append(us(start))
                require(await shell("cat /root/bb-token") == "persisted", "disk restore")
                require(boot_id(await shell(BOOT)) != original, "unexpected live restore")
            finally:
                await runtime.remove(handle, force=True)
    finally:
        runtime.close()


class Machine:
    def __init__(self):
        self.name = "bb" + uuid.uuid4().hex[:12]
        self.base = [SMOL, "--state-dir", Path.home(), "machine"]

    def args(self, op, *args):
        return [*self.base, op, "--name", self.name, *args]

    def run(self, op, *args):
        # A first local GCC archive import can take almost three minutes
        # inside machine start. Keep ordinary command timeouts separate.
        p = subprocess.run(self.args(op, *args), stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=600 if op == "start" else 180, text=True)
        require(p.returncode == 0 and (op != "exec" or not p.stderr),
                (op, p.returncode, p.stdout, p.stderr))
        return p.stdout

    def shell(self, command):
        return self.run("exec", "--", "/bin/sh", "-c", command)

    @contextmanager
    def stream(self):
        # The same one-line command runner as the namespace baselines. This
        # removes CLI launches from warm samples. Each request still execs sh.
        runner = 'while IFS= read -r line;do /bin/sh -c "$line" || exit 1; printf "\\n";done'
        argv = self.args("exec", "-i", "--stream", "--", "/bin/sh", "-c", runner)
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            def call(command):
                proc.stdin.write(command.encode() + b"\n")
                proc.stdin.flush()
                if not select.select([proc.stdout], [], [], 15)[0]:
                    raise TimeoutError("no SmolVM stream reply")
                line = proc.stdout.readline()
                require(line.endswith(b"\n"), line)
                return line.decode()[:-1]
            try:
                yield call
                proc.stdin.close()
                require(proc.wait(timeout=15) == 0, "stream exit")
                errors = proc.stderr.read()
                require(not errors, errors)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def status(self, state):
        row = json.loads(self.run("status", "--json"))
        require(row["state"] == state and row["cpus"] == 1 and row["memory_mib"] == 64
                and row["network"] is False and row["branchable"] == (state == "running"),
                "unexpected SmolVM machine state or resource limits")
        return row["pid"]

    def close(self):
        row = json.loads(self.run("status", "--json"))
        if row["state"] == "running":
            self.run("stop")
        self.run("delete", "--force")


def smolvm_bench(args, result):
    version = subprocess.check_output([SMOL, "--version"], text=True).split()[-1]
    result.update(version=version, snapshot_us=[], restore_us=[],
                  stream_setup_us=[], control="CLI lifecycle, interactive exec stream")
    for i in range(args.boots + 1):
        vm = Machine()
        start = time.perf_counter_ns()
        vm.run("create", "--image", IMAGES / (args.image + ".tar"), "--mem", "64", "--cpus", "1")
        try:
            vm.run("start", "--branchable")
            require(vm.shell(READY) == "ready", "cold command")
            elapsed = us(start)
            if i == 0:
                result["prepare_us"].append(elapsed)
                result["cli_exec_us"] = sync_series(min(args.calls, 10), vm.shell, READY, "ready")
                start = time.perf_counter_ns()
                with vm.stream() as call:
                    require(call(READY) == "ready", "stream readiness")
                    result["stream_setup_us"].append(us(start))
                    result["exec_us"] = sync_series(args.calls, call, READY, "ready")
                    result["edit_us"] = sync_series(args.calls, call, EDIT, "bloodbox")
                    result["agent_us"] = replay(args.boots, call)
                continue
            time.sleep(.25)
            pid = vm.status("running")
            record(result, elapsed, pid)
            check_os(vm.shell(DETAILS), result)
            vm.shell("printf persisted >/tmp/snapshot-token")
            original = boot_id(vm.shell(BOOT)) + "persisted"
            require(vm.shell(IDENTITY) == original, "token missing")
            start = time.perf_counter_ns()
            vm.run("pause")
            result["snapshot_us"].append(us(start))
            require(vm.status("paused") is None, "source VMM still present")
            start = time.perf_counter_ns()
            vm.run("resume")
            require(vm.shell(READY) == "ready", "resume")
            result["restore_us"].append(us(start))
            require(vm.status("running") != pid, "unchanged process")
            require(vm.shell(IDENTITY) == original, "guest did not resume")
        finally:
            vm.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, choices=["smolvm", "boxlite"])
    parser.add_argument("--image", required=True, choices=["alpine", "ubuntu"])
    parser.add_argument("--boots", type=int, default=3)
    parser.add_argument("--calls", type=int, default=30)
    args = parser.parse_args()
    if os.getuid() == 0 or min(args.boots, args.calls) < 1:
        parser.error("run unprivileged with positive sample counts")
    result = dict(tool=args.runtime, image=args.image, memory_mib=64, cold_us=[], idle_pss_kib=[],
                  vmm_processes=[], guest_memtotal_kib=[], exec_us=[], edit_us=[], agent_us=[],
                  prepare_us=[])
    with tempfile.TemporaryDirectory(prefix="bb", dir=ROOT / ".tools") as tmp:
        path = os.environ["PATH"]
        os.environ.clear()
        os.environ.update(HOME=tmp, PATH=path)
        if args.runtime == "boxlite":
            asyncio.run(boxlite_bench(args, result))
        else:
            smolvm_bench(args, result)
    result["pss_kib"] = statistics.median(result["idle_pss_kib"])
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
