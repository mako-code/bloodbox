#!/usr/bin/env python3
"""Compare private RAM and reflink working disks on named sources.

Alternate policy on the same initial data for each pair. A guest edits and
syncs one file, sets a mark, overwrites and deletes data, then rolls back.
The mark protects both VM state and disk. Check contents, publish the disk,
close the original and validate all bytes on a separate cold guest. Exclude
validation time from the reported task latency. PSS covers the VMM process.
"""
import argparse
from contextlib import ExitStack
import hashlib
from pathlib import Path
import uuid

from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import Volume


def key():
    return "layer-" + uuid.uuid4().hex


def fill(size, value, target):
    return f"head -c {size} /dev/zero | tr '\\000' {value} >/data/{target}"


def digest(length, byte):
    state = hashlib.sha256()
    block = byte * min(length, 1 << 20)
    while length:
        n = min(len(block), length)
        state.update(block[:n])
        length -= n
    return state.hexdigest()


def verify(vm, path, expected):
    value = guest(vm, "sha256sum /data/" + path, timeout_ms=30000)
    require(value.split()[0] == expected, value)


def trial(kind, mode, size, base, checkpoint, reference):
    def open_verified():
        vm = checkpoint.branch(disk_mode=mode) if kind == "restore" else (
            Box(volume=base, disk_mode=mode, memory=128))
        try:
            require(guest(vm, "test ! -e /data/delta && cat /data/before") == "before", "start")
        except BaseException:
            vm.close()
            raise
        return vm

    ready, vm = timed(open_verified)
    after = digest(size, b"D")
    with ExitStack() as stack:
        with vm:
            require(vm.info()["private_disk"] == (mode == "memory"), "wrong disk policy")
            start = pss(vm)
            edit, _ = timed(guest, vm, fill(size, "D", "delta") + " && sync", timeout_ms=30000)
            edited = pss(vm)
            mark, _ = timed(vm.mark)
            marked = pss(vm)
            modify, _ = timed(guest, vm, "rm /data/blob /data/before && " +
                              fill(size, "X", "delta") + " && sync", timeout_ms=30000)
            rewind, _ = timed(vm.rewind)
            wake, value = timed(guest, vm, "cat /data/before")
            require(value == "before", "rollback marker")
            vm.unmark()
            verify(vm, "blob", reference)
            verify(vm, "delta", after)
            disk = Volume(key())
            publish, result = timed(vm.save_volume, disk.name)
            stack.callback(disk.delete)
            require(result["ok"], result)
        with Box(volume=disk, memory=128) as fresh:
            verify(fresh, "blob", reference)
            verify(fresh, "delta", after)
        return dict(ready_us=ready, edit_us=edit, mark_us=mark, modify_us=modify,
                    rewind_us=rewind, first_us=wake, publish_us=publish,
                    trial_us=mark+modify+rewind+wake, start_kib=start,
                    edited_kib=edited, marked_kib=marked, reflink=result["reflink"])


def measure(report, rounds, sizes):
    with ExitStack() as stack:
        empty, base = Volume.create(key(), 192), Volume(key())
        stack.callback(empty.delete)
        size = 16 << 20
        reference = digest(size, b"A")
        with Box(volume=empty, memory=128) as vm:
            guest(vm, fill(size, "A", "blob") + " && printf before >/data/before && sync",
                  timeout_ms=30000)
            verify(vm, "blob", reference)
            vm.save_volume(base.name)
            stack.callback(base.delete)
            saved = vm.begin_snapshot(key()).result(timeout=60)
            stack.callback(saved.delete)
        for kib in sizes:
            samples = {(kind,mode): [] for kind in ("fresh","restore") for mode in ("file","memory")}
            for i in range(rounds):
                order = list(samples)
                if (i // 2) % 2:
                    order = order[2:] + order[:2]
                for kind, mode in order[::1 if i % 2 == 0 else -1]:
                    samples[kind,mode].append(trial(kind, mode, kib << 10, base, saved, reference))
            for (kind, mode), rows in samples.items():
                report.record(kind, rows, mutation_kib=kib, disk_mode=mode)
        with Box(volume=base, memory=128) as vm:
            guest(vm, "test ! -e /data/delta")
            verify(vm, "blob", reference)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=12, type=int)
    p.add_argument("--kib", type=int, nargs="+", default=[4, 16384, 65536])
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/layers.json")
    args = p.parse_args()
    require(args.rounds >= 1 and all(1 <= n <= 98304 for n in args.kib), "invalid size or count")
    run = Run(args.output, ["vmlinux-storage", "alpine.sqfs", "../bench/layers.py"], __doc__)
    measure(run, args.rounds, args.kib)
    run.finish()
