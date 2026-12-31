#!/usr/bin/env python3
"""Same-host, checked round trips. Run from the repository root."""
import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box, __version__
if __package__:
    from .workload import replay
    from .matrix import measure_matrix
else:
    from workload import replay
    from matrix import measure_matrix

READY = "printf ready"
EDIT = "printf bloodbox > /tmp/agent.txt && cat /tmp/agent.txt"
BOOT_ID = "cat /proc/sys/kernel/random/boot_id; cat /tmp/snapshot-token"
PROCESS_TOOLS = ["bubblewrap", "crun", "runc", "gvisor"]
TOOLS = ["bloodbox", "microsandbox", "firecracker", "qemu", "cloud-hypervisor", "libkrun", "boxlite", "smolvm",
         *PROCESS_TOOLS]
RESULTS = ROOT / "bench/results"


def since(ns):
    return (time.perf_counter_ns() - ns) / 1000


def series(count, call, expected):
    samples = []
    for i in range(count + 1):
        start = time.perf_counter_ns()
        value = call()
        elapsed = since(start)
        if value != expected:
            raise RuntimeError(f"expected {expected!r}, got {value!r}")
        if i:
            samples.append(elapsed)
    return samples


def command(box, cmd):
    value = box.checked("exec", cmd=cmd)
    if value["stderr"] or value["stdout_truncated"]:
        raise RuntimeError(value)
    return value["stdout"]


def pss(box):
    lines = Path(f"/proc/{box.process.pid}/smaps_rollup").read_text().splitlines()
    return int(next(line.split()[1] for line in lines if line.startswith("Pss:")))


def checkpoint_trial(image, result, *, durable, measure_pool=False):
    """Check one first save in its own VM. Only the default trial supplies other metrics."""
    name = "bench-" + uuid.uuid4().hex
    delta = name + "-d"
    try:
        start = time.perf_counter_ns()
        with Box(image) as box:
            if command(box, READY) != "ready":
                raise RuntimeError("cold boot failed")
            launch = since(start)
            time.sleep(0.25)
            idle = pss(box)
            command(box, "printf persisted >/tmp/snapshot-token")
            boot_id = command(box, BOOT_ID)
            if len(boot_id) != 46 or not boot_id.endswith("\npersisted"):
                raise RuntimeError("missing boot ID")
            start = time.perf_counter_ns()
            saved = box.snapshot(name) if durable else box.snapshot(name, durable=False)
            elapsed = since(start)
            if saved["durable"] is not durable:
                raise RuntimeError("unexpected snapshot durability")
            if durable:
                result["cold_us"].append(launch)
                result["idle_pss_kib"].append(idle)
                result["synced_us"].append(elapsed)
                result["snapshot_methods"].append(saved["snapshot_method"])
                result["ram_written_kib"].append(saved["ram_written_bytes"] // 1024)
                result["checkpoint_kib"].append(
                    (ROOT / f"state/{image}.64.{name}.bb").stat().st_blocks / 2)
            else:
                result["snapshot_us"].append(elapsed)
        start = time.perf_counter_ns()
        with Box(image, snapshot=name) as branch:
            if command(branch, READY) != "ready":
                raise RuntimeError("restore failed")
            restored = since(start)
            if command(branch, BOOT_ID) != boot_id:
                raise RuntimeError("boot ID changed")
            if not durable:
                return
            result["restore_us"].append(restored)
            branch.write("delta", "changed")
            start = time.perf_counter_ns()
            reply = branch.snapshot(delta)
            result["incremental_us"].append(since(start))
            result["reflink"] = reply["reflink"]
            with Box(image, snapshot=delta) as child:
                if child.read("delta") != "changed":
                    raise RuntimeError("lost checkpoint delta")
            if measure_pool:
                # Include the parent in the PSS average. Count only live VMMs.
                with ExitStack() as stack:
                    pool = [branch]
                    for _ in range(7):
                        sibling = stack.enter_context(Box(image, snapshot=name))
                        if command(sibling, READY) != "ready":
                            raise RuntimeError("clone failed")
                        pool.append(sibling)
                    result["pool8_pss_kib_per_vm"] = sum(map(pss, pool)) / len(pool)
                branch.checked("park", name=name + "-p")
                result["parked_pss_kib"] = pss(branch)
    finally:
        for tag in [name, delta, name + "-p"]:
            (ROOT / f"state/{image}.64.{tag}.bb").unlink(missing_ok=True)


def bloodbox(image, boots, calls):
    result = dict(tool="bloodbox", version=__version__, image=image, memory_mib=64,
                  checkpoint_timing="separate", idle_pss_kib=[],
                  cold_us=[], restore_us=[], snapshot_us=[], incremental_us=[],
                  synced_us=[], checkpoint_kib=[], snapshot_methods=[], ram_written_kib=[])
    for i in range(boots):
        # A second save could reuse the first. Alternate which VM runs first.
        order = (True, False) if i % 2 == 0 else (False, True)
        for durable in order:
            checkpoint_trial(image, result, durable=durable, measure_pool=durable and i == boots - 1)
    with Box(image) as box:
        command(box, READY)
        result["exec_us"] = series(calls, lambda: command(box, READY), "ready")
        result["edit_us"] = series(calls, lambda: command(box, EDIT), "bloodbox")
        box.write("agent.txt", "bloodbox")
        result["read_us"] = series(calls, lambda: box.read("agent.txt"), "bloodbox")
        result["agent_us"] = replay(boots, lambda cmd: command(box, cmd))
        result["ping_us"] = series(calls, lambda: box.checked("ping")["code"], 0)
    result["pss_kib"] = statistics.median(result["idle_pss_kib"])
    return result


def oci_command(tool, binary, root, runner):
    """Same read-only image, private namespaces and tmpfs for each OCI runtime."""
    bundle = root.parent
    config = {
        "ociVersion": "1.0.2",
        "process": {
            "terminal": False, "user": {"uid": 0, "gid": 0},
            "args": ["/bin/sh", "-c", runner], "env": ["PATH=/usr/bin:/bin"],
            "cwd": "/tmp", "noNewPrivileges": True, "capabilities": {}
        },
        "root": {"path": root.name, "readonly": True},
        "hostname": "bench",
        "mounts": [
            dict(destination="/proc", type="proc", source="proc",
                 options=["noexec", "nosuid", "nodev", "ro"]),
            dict(destination="/dev", type="tmpfs", source="tmpfs",
                 options=["nosuid", "mode=755", "size=1m"]),
            dict(destination="/tmp", type="tmpfs", source="tmpfs",
                 options=["nosuid", "nodev", "size=32m", "mode=1777"]),
        ],
        "linux": {
            "namespaces": [dict(type=t) for t in ["user", "pid", "network", "ipc", "uts", "mount"]],
            "uidMappings": [dict(containerID=0, hostID=os.getuid(), size=1)],
            "gidMappings": [dict(containerID=0, hostID=os.getgid(), size=1)],
        },
    }
    (bundle / "config.json").write_text(json.dumps(config))
    (bundle / "state").mkdir(mode=0o700, exist_ok=True)
    args = [binary, "--root", str(bundle / "state")]
    if tool == "crun":
        args += ["--cgroup-manager=disabled"]
    if tool == "gvisor":
        args += ["--network=none", "--ignore-cgroups"]
    return args + ["run", "bench"]


def unprivileged(tool, image, boots, calls):
    if not os.getuid():
        raise RuntimeError("run process baselines as an unprivileged user")
    binary = {"bubblewrap": "bwrap", "gvisor": ROOT / ".tools/gvisor/runsc"}.get(tool, tool)
    version = subprocess.check_output([binary, "--version"], text=True).splitlines()[0].split()[-1]
    result = dict(tool=tool, version=version, image=image, cold_us=[])
    # A persistent sh runner executes the same fixed one-line scripts. This
    # fixture only accepts benchmark constants. It has no direct file API.
    runner = 'while IFS= read -r cmd; do /bin/sh -c "$cmd" || exit 1; printf "\\n"; done'
    with tempfile.TemporaryDirectory(dir=ROOT / "build") as tmp:
        path = Path(tmp)/"root"
        subprocess.run(["unsquashfs", "-no-xattrs", "-processors", "2", "-d", path,
                        ROOT / f"build/{image}.sqfs"], check=True, stdout=subprocess.DEVNULL)
        if tool == "bubblewrap":
            args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                    "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", path, "/",
                    "--tmpfs", "/tmp", "--dev", "/dev", "--proc", "/proc", "--chdir", "/tmp",
                    "/bin/sh", "-c", runner]
        else:
            args = oci_command(tool, binary, path, runner)
        for i in range(boots):
            start = time.perf_counter_ns()
            with subprocess.Popen(args, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                def run(cmd):
                    proc.stdin.write(cmd.encode() + b"\n")
                    proc.stdin.flush()
                    return proc.stdout.readline()
                if run(READY) != b"ready\n":
                    raise RuntimeError(f"{tool} start failed")
                result["cold_us"].append(since(start))
                if i == boots - 1:
                    result["exec_us"] = series(calls, lambda: run(READY), b"ready\n")
                    result["edit_us"] = series(calls, lambda: run(EDIT), b"bloodbox\n")
                    result["agent_us"] = replay(boots, lambda cmd: run(cmd).decode().removesuffix("\n"))
                proc.stdin.close()
                if proc.wait(timeout=5):
                    raise RuntimeError(f"{tool} exited with a failure")
    return result


def benchmark(tool, image, boots, calls):
    if tool == "bloodbox":
        return bloodbox(image, boots, calls)
    if tool in PROCESS_TOOLS:
        return unprivileged(tool, image, boots, calls)
    python = sys.executable
    script, opts = "firecracker_bench.py", ["--runtime", tool]
    flags = []
    if tool == "microsandbox":
        python = ROOT / ".tools/bench/bin/python"
        script, opts = "microsandbox_bench.py", []
    elif tool in {"boxlite", "smolvm"}:
        if tool == "boxlite":
            python = ROOT / ".tools/boxlite/bin/python"
        script, flags = "agent_vms.py", ["-I"]
    return json.loads(subprocess.check_output(
        [python, *flags, ROOT / "bench" / script, *opts, "--image", image,
         "--boots", str(boots), "--calls", str(calls)], cwd=ROOT, timeout=1800))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boots", type=int, default=20)
    parser.add_argument("--blocks", type=int, default=1, help="rotate tool order across equal blocks")
    parser.add_argument("--calls", type=int, default=200)
    parser.add_argument("--tools", nargs="+", choices=TOOLS, default=TOOLS)
    parser.add_argument("--images", nargs="+", choices=["alpine", "ubuntu"], default=["alpine", "ubuntu"])
    parser.add_argument("--report", action="store_true", help="summarize the saved runs only")
    parser.add_argument("--results", type=Path, default=RESULTS, help="directory for raw JSON")
    args = parser.parse_args()
    if min(args.boots, args.calls) < 1:
        parser.error("boots and calls must be positive")
    if (args.blocks < 1 or args.boots % args.blocks or args.calls % args.blocks or
            len(set(args.images)) != len(args.images) or len(set(args.tools)) != len(args.tools)):
        parser.error("use distinct tools and images, and a block count that divides both counts")
    args.results.mkdir(exist_ok=True, parents=True)
    if not args.report:
        measure_matrix(args, benchmark)
    for image in args.images:
        for tool in args.tools:
            path = args.results / f"{tool}-{image}.json"
            data = json.loads(path.read_text())
            print(f"{tool} {image}  (microseconds, median / p95)")
            for key, values in data.items():
                if key.endswith("_us"):
                    p95 = sorted(values)[math.ceil(len(values) * .95)-1]
                    print(f"  {key:16} {statistics.median(values):10.1f} / {p95:10.1f}")
                if (key.endswith("kib") or key.endswith("per_vm")) and not isinstance(values, list):
                    print(f"  {key:16} {values/1024:.2f} MiB")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
