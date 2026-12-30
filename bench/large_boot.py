#!/usr/bin/env python3
"""First checked result on both sides of the x86 device aperture and on large guests.

Run one VM at a time. An optional reference VMM under build/ uses identical
inputs in a separate empty directory. Alternate order within each pair.
Wall time includes starting the VMM, preparing translations and executing
the first shell command. Memory is process PSS after that first reply.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time

from launch import version
from measure import Box, ROOT, Run, pss, require
import bloodbox


def launch(path, mode, ram, cpus, kernel):
    before = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        begin = time.perf_counter_ns()
        with Box("alpine", cpus=cpus, memory=ram, page_policy=mode,
                 kernel=None if kernel == "fast" else kernel) as vm:
            code = ("set -eu; grep ^MemTotal /proc/meminfo; grep ^oom_kill /proc/vmstat; "
                    "grep -c ^processor /proc/cpuinfo; id -u")
            r = vm.checked("exec", cmd=code, timeout_ms=30000)
            first = (time.perf_counter_ns()-begin)/1000
            mem, oom, processors, uid = r["stdout"].splitlines()
            require(int(mem.split()[1]) > ram * 900 and oom == "oom_kill 0" and
                    int(processors) == cpus and uid == "1000" and not r["stderr"], r)
            footprint = pss(vm)
            info, counters = vm.info(), vm.metrics()
            require(mode == "auto" or mode == info["page_policy"], info)
            stats = dict(first_us=first, pss_kib=footprint, setup_us=info["setup_us"],
                         hint_us=info["hint_us"], policy=info["page_policy"],
                         memory_kib=int(mem.split()[1]), cpu_us=counters["cpu_us"],
                         counters=counters)
            cpu = counters.get("vcpu")
            if cpu:
                stats["page_faults"] = cpu["pf_fixed"]
        stats["total_us"] = (time.perf_counter_ns()-begin)/1000
        return stats
    finally:
        bloodbox.ROOT = before


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", type=int, default=4)
    p.add_argument("--mib", nargs="+", type=int, default=[3072, 3073, 3120, 8192, 32768, 65536])
    p.add_argument("--cpus", nargs="+", type=int, choices=range(1, 33), default=[1, 32])
    p.add_argument("--modes", nargs="+", choices=("small", "auto", "huge"), default=["small"])
    p.add_argument("--kernels", nargs="+", choices=("fast", "ubuntu"), default=["fast"])
    p.add_argument("--baseline", help="trusted earlier VMM filename under build/")
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/large-boot.json")
    args = p.parse_args()
    if not 1 <= args.rounds <= 256 or not all(1024 <= n <= 65536 for n in args.mib):
        p.error("use 1-256 rounds and 1024-65536 MiB")
    files = ["libbbchannel.so", "initrd", "vmlinux", "vmlinux-smp", "alpine.sqfs"]
    if "ubuntu" in args.kernels:
        files += ["kernels/ubuntu/vmlinuz", "kernels/ubuntu/initrd"]
    binaries = ["bloodbox"]
    if args.baseline:
        if Path(args.baseline).name != args.baseline or args.baseline == "bloodbox":
            p.error("specify a separate trusted build filename")
        binaries.append(args.baseline)
    run = Run(args.output, files + binaries[1:] + ["../bench/large_boot.py"], __doc__)
    with ExitStack() as stack:
        paths = {v:stack.enter_context(version(v, files)) for v in binaries}
        for kernel in args.kernels:
            for mode in args.modes:
                for n in args.cpus:
                    for mib in args.mib:
                        trials = {v:[] for v in binaries}
                        for seq in range(args.rounds):
                            order = binaries if seq%2 == 0 else binaries[::-1]
                            for index, v in enumerate(order):
                                row = launch(paths[v], mode, mib, n, kernel)
                                trials[v].append(dict(row, round=seq, order=index))
                        for v, rows in trials.items():
                            run.record("large-boot", rows, kernel=kernel, policy=mode, cpus=n,
                                       memory_mib=mib, binary=v)
    run.finish()


if __name__ == "__main__":
    main()
