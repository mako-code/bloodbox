#!/usr/bin/env python3
"""Measure and verify a stack of whole-VM savepoints with a writable ext4 disk.

The guest changes one block, scattered blocks or the whole file per step.
Every edit includes sync. Direct I/O bypasses the guest page cache for all
checksums, including the final leaf and each undo. Times exclude validation.
PSS growth includes the guest, disk mapping and controller as seen in the VMM
process. File mode can also consume filesystem blocks outside this measure.
"""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import statistics
from uuid import uuid4

from launch import version
from measure import Box, ROOT, Run, guest, pss, require, timed
import bloodbox
from sdk import storage


def digest(vm):
    line = guest(vm, "set -o pipefail; dd if=/data/blob iflag=direct bs=256k 2>/dev/null | sha256sum",
                 timeout_ms=60000)
    return line.split()[0]


def whole(size, value):
    return rf"set -o pipefail; head -c {size} /dev/zero | tr '\000' {value} >/data/blob && sync"


def change(data, workload, i, levels):
    value = chr(65+i)
    if workload == "rewrite":
        data[:] = value.encode()*len(data)
        return whole(len(data), value)
    # Spread the writes across the file. Touch both ends explicitly.
    pages = len(data)//4096
    places = [i*(pages-1)//max(1,levels-1)]
    if workload == "scatter":
        places = range(i%8, pages, max(8, pages//24))
    edits = ["set -e"]
    for page in places:
        data[page*4096:page*4096+4096] = value.encode()*4096
        edits.append(rf"head -c 4096 /dev/zero | tr '\000' {value} | "
                     f"dd of=/data/blob bs=4096 seek={page} conv=notrunc 2>/dev/null")
    return "; ".join(edits+["sync"])


def sample(path, mib, mode, workload, args):
    prior = bloodbox.ROOT, storage.STATE
    bloodbox.ROOT, storage.STATE = path, path/"state"
    try:
        with ExitStack() as stack:
            disk = storage.Volume.create("disk-"+uuid4().hex, max(64, mib*2+32))
            stack.callback(disk.delete)
            vm = stack.enter_context(Box(volume=disk, memory=max(128, mib*2+64), cpus=args.cpus,
                                         disk_mode=mode))
            require(vm.info()["private_disk"] == (mode == "memory"), "unexpected backing")
            vm.mark()
            data = bytearray(b"z")*(mib << 20)
            guest(vm, whole(len(data), "z"), timeout_ms=60000)
            require(digest(vm) == sha256(data).hexdigest(), "initial data mismatch")
            before = pss(vm)
            tickets, results = [], []
            for i in range(args.levels):
                initial = sha256(data).hexdigest()
                create, ticket = timed(vm.create_savepoint)
                tickets.append((ticket, initial))
                command = change(data, workload, i, args.levels)
                edit, _ = timed(guest, vm, command, timeout_ms=60000)
                results.append(dict(level=i+1, create_us=create, edit_us=edit))
            stacked = pss(vm)
            info = vm.info()
            usage = {k:v for k,v in info.items() if k.startswith("savepoint_") and k.endswith("_bytes")}
            require(info["savepoint_depth"] == args.levels, info)
            require(digest(vm) == sha256(data).hexdigest(), "leaf mismatch")
            for i in reversed(range(args.levels)):
                ticket, expected = tickets.pop()
                undo, status = timed(vm.rollback, ticket)
                require(status["ticket"] == ticket and status["savepoint_depth"] == i, status)
                require(digest(vm) == expected, ("disk mismatch", i))
                results[i].update(rollback_us=undo, internal_us=status["rewind_us"])
            end = vm.info()
            require(not any(end[k] for k in usage), "outstanding disk or RAM allocations")
            after = pss(vm)
            vm.rewind()
            guest(vm, "test ! -e /data/blob")
            vm.unmark()
            totals = {k:sum(r[k] for r in results) for k in ("create_us","edit_us","rollback_us")}
            return dict(before_kib=before, stacked_kib=stacked, growth_kib=stacked-before,
                        after_kib=after, levels=results, usage=usage, full_checks=args.levels+2,
                        **{k:statistics.median(r[k] for r in results) for k in totals},
                        **{k.replace("_us","_total_us"):v for k,v in totals.items()},
                        total_us=sum(totals.values()))
    finally:
        bloodbox.ROOT, storage.STATE = prior


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", default=4, type=int)
    parser.add_argument("--levels", type=int, default=16)
    parser.add_argument("--mib", type=int, nargs="+", default=[4,32])
    parser.add_argument("--cpus", type=int, default=1)
    parser.add_argument("--modes", choices=("memory","file"), nargs="+", default=["memory","file"])
    workloads = ("edit","scatter","rewrite")
    parser.add_argument("--workloads", choices=workloads, nargs="+", default=workloads)
    parser.add_argument("--baseline", help="trusted earlier VMM filename under build/")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/volume-levels.json")
    args = parser.parse_args()
    if not (1 <= args.rounds <= 128 and 1 <= args.levels <= 16 and 1 <= args.cpus <= 32
            and all(1 <= i <= 256 for i in args.mib)
            and all(len(set(v)) == len(v) for v in (args.mib, args.workloads, args.modes))):
        parser.error("choose distinct values, 1–128 rounds, 1–16 levels, 1–32 CPUs and 1–256 MiB")
    files = ["libbbchannel.so","alpine.sqfs","initrd","vmlinux","vmlinux-storage"]
    versions = ["bloodbox"]
    if args.baseline:
        if Path(args.baseline).name != args.baseline or args.baseline in ("bloodbox",".",".."):
            parser.error("choose a separate trusted build filename")
        versions.append(args.baseline)
    report = Run(args.output, files+versions[1:]+["../bench/volume_levels.py","../bloodbox.py",
                                                "../sdk/storage.py"], __doc__)
    with ExitStack() as stack:
        paths = {v:stack.enter_context(version(v, files)) for v in versions}
        for size in args.mib:
            for mode in args.modes:
                for workload in args.workloads:
                    samples = {v:[] for v in versions}
                    for n in range(args.rounds):
                        for i, v in enumerate(versions if n%2 == 0 else versions[::-1]):
                            row = sample(paths[v], size, mode, workload, args)
                            samples[v].append(dict(row, round=n, order=i))
                    for v, rows in samples.items():
                        report.record("volume_levels", rows, binary=v, cpus=args.cpus, levels=args.levels,
                                      file_mib=size, disk_mode=mode, workload=workload)
    report.finish()


if __name__ == "__main__":
    main()
