#!/usr/bin/env python3
"""End-to-end latency benchmark for microsandbox (local KVM backend).

Prints one JSON object on stdout; diagnostics go to stderr. All *_us values are
raw wall-clock samples in microseconds. See bench/microsandbox.md.
"""

import argparse
import asyncio
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path
from workload import STEPS

ROOT = Path(__file__).resolve().parent.parent
MSB_HOME = ROOT / ".tools" / "msb"

# Must happen before the SDK is imported. Dropping inherited MSB_* settings also
# makes sure no remote backend, profile or API key can be picked up.
for _key in [k for k in os.environ if k.startswith("MSB_")]:
    del os.environ[_key]
os.environ["HOME"] = os.environ["MSB_HOME"] = str(MSB_HOME)

import microsandbox  # noqa: E402
from microsandbox import Network, PullPolicy, Sandbox, Snapshot  # noqa: E402
from microsandbox._runtime import msb_path  # noqa: E402
from microsandbox.types import NetworkPolicy, RestoreNetwork  # noqa: E402

IMAGES = {"alpine": "alpine:3.25", "ubuntu": "ubuntu:24.04"}
FILE = "/tmp/agent.txt"
READY = "printf ready"
EDIT = f"printf bloodbox > {FILE} && cat {FILE}"
BOOT_ID = "cat /proc/sys/kernel/random/boot_id; cat /tmp/snapshot-token"
PREFIX = f"bb{os.getpid()}"
IDLE_SETTLE_S = 0.25


def log(message):
    print(message, file=sys.stderr, flush=True)


def elapsed_us(start_ns):
    return (time.perf_counter_ns() - start_ns) / 1000


def ensure_image(reference):
    """Pull once, outside any timed section; sandboxes use PullPolicy.NEVER."""
    msb = str(msb_path())
    cached = subprocess.run(
        [msb, "image", "inspect", reference], capture_output=True, timeout=60
    )
    if cached.returncode != 0:
        log(f"pulling {reference}")
        subprocess.run(
            [msb, "pull", "--quiet", reference],
            check=True, stdout=sys.stderr, timeout=600,
        )


def check(output, expected):
    if output.exit_code != 0 or output.stdout_bytes != expected or output.stderr_bytes:
        raise RuntimeError(
            f"unexpected result: exit={output.exit_code} "
            f"stdout={output.stdout_bytes!r} stderr={output.stderr_bytes!r}"
        )


async def sh(sandbox, script):
    return await sandbox.exec("/bin/sh", ["-c", script])


async def destroy(name):
    try:
        await (await Sandbox.get(name)).destroy(force=True)
    except microsandbox.SandboxNotFoundError:
        pass


async def cold_boot(name, args):
    start = time.perf_counter_ns()
    sandbox = await Sandbox.create(
        name,
        image=IMAGES[args.image],
        cpus=1,
        memory=args.memory,
        network=Network.none(),
        pull_policy=PullPolicy.NEVER,
    )
    output = await sh(sandbox, READY)
    took = elapsed_us(start)
    check(output, b"ready")
    return sandbox, took


async def snapshot_and_restore(sandbox, name, args):
    """One full (RAM + disk) snapshot, restored while the source is gone."""
    group, clone = f"{name}s", f"{name}r"
    check(await sh(sandbox, "printf persisted >/tmp/snapshot-token"), b"")
    boot_id = (await sh(sandbox, BOOT_ID)).stdout_bytes
    if len(boot_id) != 46 or not boot_id.endswith(b"\npersisted"):
        raise RuntimeError("guest identity unavailable")
    try:
        start = time.perf_counter_ns()
        await sandbox.snapshot(group, initial_checkpoint="base", full=True)
        snapshot_us = elapsed_us(start)
        await destroy(name)

        start = time.perf_counter_ns()
        restored = await Sandbox.restore(
            group,
            name=clone,
            network=RestoreNetwork(policy=NetworkPolicy.none()),
        )
        output = await sh(restored, READY)
        restore_us = elapsed_us(start)
        check(output, b"ready")
        # Same boot_id means the running guest was resumed, not booted again.
        check(await sh(restored, BOOT_ID), boot_id)
        return snapshot_us, restore_us
    finally:
        await destroy(clone)
        await remove_snapshot(group)


async def remove_snapshot(group):
    msb = str(msb_path())
    result = await asyncio.to_thread(
        subprocess.run,
        [msb, "snapshot", "remove", "--all", group],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        log(f"could not remove snapshot {group}: {result.stderr.strip()}")


def pss_kib(name):
    """PSS of the `msb machine` process running this VM, or None if unreadable."""
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            argv = (proc / "cmdline").read_bytes().split(b"\0")
            if argv[1:4] != [b"machine", b"--name", name.encode()]:
                continue
            for line in (proc / "smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    return int(line.split()[1])
        except OSError:
            continue
    return None


async def timed(count, operation, verify):
    """Run once untimed as warm-up, then collect `count` samples."""
    samples = []
    for index in range(count + 1):
        start = time.perf_counter_ns()
        result = await operation()
        took = elapsed_us(start)
        verify(result)
        if index:
            samples.append(took)
    return samples


def check_read(data):
    if data != b"bloodbox":
        raise RuntimeError(f"unexpected file content: {data!r}")


async def benchmark(args):
    result = {
        "tool": "microsandbox",
        "version": version("microsandbox"),
        "image": IMAGES[args.image],
        "memory_mib": args.memory,
        "cold_us": [],
    }
    snapshots, restores, idle = [], [], []
    for index in range(args.boots):
        name = f"{PREFIX}c{index}"
        try:
            sandbox, took = await cold_boot(name, args)
            result["cold_us"].append(took)
            await asyncio.sleep(IDLE_SETTLE_S)
            idle.append(pss_kib(name))
            if not args.no_restore:
                snap, restore = await snapshot_and_restore(sandbox, name, args)
                snapshots.append(snap)
                restores.append(restore)
        finally:
            await destroy(name)
        log(f"boot {index + 1}/{args.boots} done")

    name = f"{PREFIX}w"
    try:
        sandbox, _ = await cold_boot(name, args)
        await asyncio.sleep(IDLE_SETTLE_S)
        result["exec_us"] = await timed(
            args.calls, lambda: sh(sandbox, READY), lambda o: check(o, b"ready")
        )
        result["edit_us"] = await timed(
            args.calls, lambda: sh(sandbox, EDIT), lambda o: check(o, b"bloodbox")
        )
        result["read_us"] = await timed(
            args.calls, lambda: sandbox.fs.read(FILE), check_read
        )
        result["agent_us"] = []
        for i in range(args.boots + 1):
            start = time.perf_counter_ns()
            for cmd, expected in STEPS:
                check(await sh(sandbox, cmd), expected.encode())
            if i:
                result["agent_us"].append(elapsed_us(start))
    finally:
        await destroy(name)

    if restores:
        result["restore_us"] = restores
        result["snapshot_us"] = snapshots
    if all(idle):
        result["pss_kib"] = statistics.median(idle)
        result["idle_pss_kib"] = idle
    return result


async def run(args):
    # SIGTERM unwinds through the `finally` blocks, as Ctrl-C already does.
    asyncio.get_running_loop().add_signal_handler(
        signal.SIGTERM, asyncio.current_task().cancel
    )
    return await benchmark(args)


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boots", type=positive, default=10)
    parser.add_argument("--calls", type=positive, default=100)
    parser.add_argument("--image", choices=sorted(IMAGES), default="alpine")
    parser.add_argument("--memory", type=positive, default=64, metavar="MIB")
    parser.add_argument("--no-restore", action="store_true",
                        help="skip the snapshot and restore samples")
    args = parser.parse_args()
    MSB_HOME.mkdir(parents=True, exist_ok=True)
    ensure_image(IMAGES[args.image])
    print(json.dumps(asyncio.run(run(args))))


if __name__ == "__main__":
    main()
