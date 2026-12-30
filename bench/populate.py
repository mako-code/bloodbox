#!/usr/bin/env python3
"""Compare up-front physical RAM allocation on a fresh sparse Linux VM.

Each timing follows a warm-up shell command which returns unused pages.
Test a fresh VM per sample and verify that the call preserved workspace
and process state. CPU times include every vCPU thread and the caller.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path

from launch import version
from measure import Box, ROOT, Run, cpu_clock, pss, require, timed
import bloodbox


def sample(path, cpus, ram, seedable, workers):
    before = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        with Box(memory=ram, cpus=cpus, seedable=seedable, page_policy="small") as vm:
            vm.checked("shell", source="n=17; printf test >state")
            clock = cpu_clock(vm.process.pid)
            idle = pss(vm)
            start = clock()
            elapsed, reply = timed(vm.populate_memory, ram, workers=workers)
            used = (clock()-start)/1000
            allocated = pss(vm)
            require(reply["populated_kib"] == ram*1024 and reply["prefetched_kib"] == ram*1024, reply)
            require(vm.shell("printf '%s' \"$n\"; cat state")["stdout"] == "17test", "state changed")
            trim, _ = timed(vm.trim)
            return dict(populate_us=elapsed, cpu_us=used, trim_us=trim, idle_kib=idle,
                        allocated_kib=allocated, trimmed_kib=pss(vm))
    finally:
        bloodbox.ROOT = before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--mib", type=int, default=512)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 4, 8])
    parser.add_argument("--baseline")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/populate.json")
    args = parser.parse_args()
    if not (1 <= args.rounds <= 256 and 1 <= min(args.workers) <= max(args.workers) <= 32
            and 64 <= args.mib <= 65536 and len(set(args.workers)) == len(args.workers)):
        parser.error("choose 1..256 rounds, 64..65536 MiB and unique worker counts from 1 to 32")
    versions = ["bloodbox"]
    if args.baseline:
        if Path(args.baseline).name != args.baseline or args.baseline == "bloodbox":
            parser.error("baseline must name a different trusted VMM under build/")
        versions.append(args.baseline)
    files = ("libbbchannel.so", "vmlinux", "vmlinux-smp", "initrd", "alpine.sqfs")
    output = Run(args.output, [*versions, *files, "../bench/populate.py", "../bloodbox.py"], __doc__)
    cpus = max(args.workers)
    with ExitStack() as stack:
        environments = {v:stack.enter_context(version(v, files)) for v in versions}
        for seedable in (True, False):
            rows = {(v,w):[] for w in args.workers for v in versions}
            for i in range(-1,args.rounds):
                position = i % len(args.workers)
                order = args.workers[position:] + args.workers[:position]
                for j,workers in enumerate(order):
                    for k,v in enumerate(versions if (i+j)%2 else versions[::-1]):
                        row = sample(environments[v], cpus, args.mib, seedable, workers)
                        if i >= 0:
                            rows[v,workers].append(dict(pair=i, position=j*len(versions)+k, **row))
            for (v,w),samples in rows.items():
                output.record("populate", samples, cpus=cpus, memory_mib=args.mib, workers=w,
                              seedable=seedable, version=v)
    output.finish()


if __name__ == "__main__":
    main()
