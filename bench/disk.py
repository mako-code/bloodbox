#!/usr/bin/env python3
"""Measure and verify a populated ext4 template on both disk paths."""
import argparse
import hashlib
from pathlib import Path
import uuid

from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import Volume


def benchmark(templates, copied, size, cycle):
    created, vm = timed(templates.branch, copy_disk=copied)
    with vm:
        info = vm.info()
        require(info["private_disk"] != copied, "private mapping unavailable")
        probe = ("test ! -e /data/delta && test $(stat -c %s /data/base) = "
                 f"{size << 20} && cat /data/state")
        first, data = timed(guest, vm, probe)
        require(data == "clean\n", data)
        before = pss(vm)
        write, _ = timed(guest, vm, f"echo {cycle} >/data/state && sync")
        mark, _ = timed(vm.mark)
        guest(vm, "dd if=/dev/zero of=/data/delta bs=1M count=8 2>/dev/null && "
                  "rm /data/base && echo other >/data/state && sync")
        modified = pss(vm)
        rewind, _ = timed(vm.rewind)
        require(guest(vm, probe) == f"{cycle}\n", "mark lost writes")
        vm.unmark()
        reset, _ = timed(vm.rewind)
        check, data = timed(guest, vm, probe)
        require(data == "clean\n", data)
        return dict(branch_us=created, first_us=first, ready_us=created+first,
                    write_us=write, mark_us=mark, local_rewind_us=rewind, rewind_us=reset,
                    verify_us=check, before_kib=before, modified_kib=modified, final_kib=pss(vm))


def measure(run, size, rounds):
    volume = Volume.create("disk-" + uuid.uuid4().hex, max(96, size+size//4+64))
    try:
        with Box(volume=volume, memory=128) as source:
            guest(source, f"head -c {size << 20} /dev/zero | tr '\\000' x >/data/base; "
                  "echo clean >/data/state && sync", timeout_ms=120000)
            prep, seed = timed(source.template)
        with seed:
            samples = {True: [], False: []}
            for i in range(rounds):
                for copied in (i % 2 == 0, i % 2 != 0):
                    samples[copied].append(benchmark(seed, copied, size, i))
            # Verify content on an independent branch after all mutations.
            with seed.branch() as vm:
                value = guest(vm, "sha256sum /data/base", timeout_ms=120000).split()[0]
                expected = hashlib.sha256()
                for _ in range(size):
                    expected.update(b"x" * (1 << 20))
                require(value == expected.hexdigest(), "template was modified")
            for copied, data in samples.items():
                run.record("copy" if copied else "private", data, size_mib=size, template_us=prep)
    finally:
        volume.delete()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=12, type=int)
    p.add_argument("--mib", type=int, nargs="+", default=[32, 256, 512])
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/disk.json")
    args = p.parse_args()
    require(args.rounds >= 1 and all(1 <= n <= 2048 for n in args.mib), "invalid size or count")
    suite = Run(args.output, ["vmlinux-storage", "alpine.sqfs"],
                "Alternate the old working file and private mappings on the same sealed 128 MiB "
                "VM template. File size excludes ext4 metadata. First tool checks byte count and "
                "reads the marker. Each branch overwrites, deletes, syncs and verifies two levels "
                "of rollback. PSS excludes template pages not mapped by the VMM and host cache.")
    for size in args.mib:
        measure(suite, size, args.rounds)
    suite.finish()
