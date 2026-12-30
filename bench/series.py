#!/usr/bin/env python3
"""Measure standalone durable saves after each of a series of small guest edits.

Each mode starts in a separate fresh VM. Rotate their order every round. A first
save pays setup costs, then time each subsequent save. Every call changes an
equal-length file. Background measurements include capture separately from total
time to durability. Record edit cost separately to expose overhead from dirty
tracking. Remove each predecessor before restoring the next checkpoint in a
separate VM. RAM writes count bytes submitted by the VMM for guest memory,
excluding header, disk, metadata, reflinks and internal filesystem work.
The trained mode runs a warmup on the initial checkpoint only. Its cost
is included in the initial capture and the amortized total.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time
import uuid

from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import Snapshot

CONFIGS = {
    "alpine": dict(image="alpine", memory=64),
    "ubuntu": dict(image="ubuntu", memory=64),
    "stock": dict(image="alpine", kernel="ubuntu", memory=384),
    "large": dict(image="alpine", memory=384),
}
MODES = ("full", "rolling", "background", "tracked", "tracked-background", "trained")


def capture(vm, mode, snap, initial=False):
    start = time.perf_counter_ns()
    if mode.endswith("background"):
        job = vm.begin_snapshot(snap.name, track_changes=mode.startswith("tracked"))
        capture_us = (time.perf_counter_ns() - start) / 1000
        published = job.result(timeout=120)
        require(published == snap, "unexpected destination")
        method, written, tracking = job.snapshot_method, job.ram_written_bytes, job.tracking
    else:
        response = vm.snapshot(snap.name, incremental=mode != "full",
                               track_changes=mode in ("tracked", "trained"),
                               warmup="cat status" if mode == "trained" and initial else None)
        capture_us = (time.perf_counter_ns() - start) / 1000
        require(response["durable"], response)
        method, written = response["snapshot_method"], response["ram_written_bytes"]
        tracking = response["tracking"]
        if mode == "full":
            require(method == "full", response)
    total_us = (time.perf_counter_ns() - start) / 1000
    return dict(capture_us=capture_us, durable_us=total_us, method=method, tracking=tracking,
                written_kib=written//1024, pss_kib=pss(vm),
                allocated_kib=snap.describe()["allocated_bytes"] // 1024)


def cleanup(snap):
    try:
        snap.delete()
    except FileNotFoundError:
        pass


def profile(report, name, rounds, modes):
    config = CONFIGS[name]
    rows = {k: [] for k in modes}
    first = {}
    check = None
    with ExitStack() as stack:
        guests = {}
        last = {}
        for m in rows:
            vm = stack.enter_context(Box(**config))
            guests[m] = vm
            if name == "large":
                # All bytes nonzero. A 128 MiB file lives in the guest RAM overlay.
                original = guest(vm, "head -c 134217728 /dev/zero | tr '\\000' x >large; "
                                    "sha256sum large", timeout_ms=30000)
                require(not check or original == check, "guest files differ")
                check = original
            guest(vm, "printf %08d 0 >status")
            anchor = Snapshot(name="series-"+uuid.uuid4().hex, **config)
            stack.callback(cleanup, anchor)
            first[m] = capture(vm, m, anchor, initial=True)
            last[m] = anchor
        for n in range(1, rounds+1):
            order = list(rows)
            shift = (n-1) % len(order)
            order = order[shift:] + order[:shift]
            if ((n-1) // len(order)) % 2:
                order.reverse()
            for m in order:
                vm = guests[m]
                edit, _ = timed(vm.write, "status", f"{n:08d}")
                snap = Snapshot(name="series-"+uuid.uuid4().hex, **config)
                stack.callback(cleanup, snap)
                row = capture(vm, m, snap)
                last[m].delete()
                last[m] = snap
                ready, child = timed(snap.branch)
                with child:
                    read, status = timed(child.read, "status")
                    require(status == f"{n:08d}", status)
                    row["trained_pages"] = child.info()["hint_pages"]
                    if check and (n == 1 or n == rounds):
                        require(guest(child, "sha256sum large", timeout_ms=30000) == check,
                                "RAM changed")
                row.update(restore_and_read_us=ready+read, iteration=n, edit_us=edit,
                           edit_and_save_us=edit+row["durable_us"],
                           lifecycle_us=edit+row["durable_us"]+ready+read)
                row["amortized_us"] = row["lifecycle_us"] + first[m]["durable_us"]/rounds
                rows[m].append(row)
        for m in rows:
            report.record(name, rows[m], mode=m, config=config, first=first[m])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=20, type=int)
    p.add_argument("--profiles", nargs="+", choices=list(CONFIGS), default=list(CONFIGS))
    p.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/series.json")
    args = p.parse_args()
    require(1 <= args.rounds <= 10000, "invalid count")
    inputs = [CONFIGS[k]["image"]+".sqfs" for k in args.profiles]
    if "stock" in args.profiles:
        inputs += ["kernels/ubuntu/initrd", "kernels/ubuntu/vmlinuz"]
    if (ROOT/"build/kernel-text").exists():
        inputs.append("kernel-text")
    suite = Run(args.output, inputs, __doc__)
    for name in args.profiles:
        profile(suite, name, args.rounds, args.modes)
    suite.finish()
