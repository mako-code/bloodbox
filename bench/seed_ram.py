#!/usr/bin/env python3
"""Time independent copies and in-place RAM sealing on live Linux VMs.

Each measurement starts with a new boot. Include any cost shifted onto
boot, loading the heap and resuming both timelines. Verify all bytes after
the source writes, after the child writes and after rewind. PSS covers
resident mappings of the VMM process only. Count allocated file blocks
separately. The two values can overlap and should never be added.
"""
import argparse
from itertools import product
import os
from pathlib import Path
import time

from capacity import WORKER, expected, response
from measure import Box, ROOT, Run, cpu_clock, require, timed
from working_set import footprint


def sample(kernel, cpus, ram, mib, mode, digests, preparation, workers):
    a, b, c = digests
    opened = start = time.perf_counter_ns()
    with Box("python", cpus=cpus, memory=ram, kernel=None if kernel == "fast" else kernel,
             seedable=mode == "sealed", ram_readahead=preparation == "adaptive") as vm:
        info = vm.info()
        boot = (time.perf_counter_ns() - start) / 1000
        require(info["seedable"] == (mode == "sealed"), info)
        if preparation == "adaptive":
            require(info["ram_readahead"], "adaptive RAM pass is unavailable")
        cpu = cpu_clock(vm.process.pid)
        start = time.perf_counter_ns()
        populate = trim = pre_source = pre_child = allocated = 0
        if preparation == "populate":
            # The compact kernel reports unused RAM on its first command.
            # Include that command, allocation and later trim in load time.
            vm.checked("exec", cmd=":")
            populate, reply = timed(vm.populate_memory, ram, workers=workers)
            require(reply["populated_kib"] == ram*1024, reply)
            allocated = footprint(vm)["pss_kib"]
        with vm.popen(["python", "-u", "-c", WORKER, str(mib)]) as p:
            response(p, b"", a)
            if preparation == "populate":
                trim, _ = timed(vm.trim)
            load = (time.perf_counter_ns() - start) / 1000
            before = footprint(vm)
            pre = vm.info()
            begin = cpu()
            saving = time.perf_counter_ns()
            capture, seed = (timed(vm.seal_template) if mode == "sealed"
                             else timed(vm.template, storage=mode))
            with seed:
                used = (cpu() - begin)/1000
                size = os.fstat(seed._file.fileno()).st_blocks // 2
                after = footprint(vm)
                if mode == "sealed" and preparation in ("prefetch", "populate"):
                    pre_source, reply = timed(vm.prefetch_memory, workers=workers)
                    require(reply["prefetched_kib"] > 0, reply)
                resume, _ = timed(response, p, b"B", b)
                resume += pre_source
                start = time.perf_counter_ns()
                open_us, branch = timed(seed.branch)
                with branch:
                    if preparation in ("prefetch", "populate"):
                        pre_child, reply = timed(branch.prefetch_memory, workers=workers)
                        require(reply["prefetched_kib"] > 0, reply)
                    child = branch.attach_process(p.id)
                    scan, _ = timed(response, child, b"?", a)
                    through_scan = (time.perf_counter_ns() - start) / 1000
                    checked = time.perf_counter_ns()
                    write, _ = timed(response, child, b"C", c)
                    both = footprint(vm)["pss_kib"] + footprint(branch)["pss_kib"]
                    response(p, b"?", b)
                    rewind, _ = timed(branch.rewind)
                    response(child, b"?", a)
                    if mode == "sealed":
                        vm.rewind()
                        response(p, b"?", a)
                    post, restored = vm.info(), branch.info()
                return dict(boot_us=boot, load_us=load, capture_us=capture, capture_cpu_us=used,
                            readahead={k:{field:v["readahead_"+field] for field in ("kib","us","scans")}
                                       for k,v in (("loaded",pre),("resumed",post),("branch",restored))},
                            populate_us=populate, populated_pss_kib=allocated, trim_us=trim,
                            source_prefetch_us=pre_source, child_prefetch_us=pre_child,
                            source_write_scan_us=resume, child_open_us=open_us, child_scan_us=scan,
                            child_through_scan_us=through_scan, child_write_scan_us=write,
                            child_rewind_us=rewind, summed_boot_to_capture_us=boot+load+capture,
                            summed_capture_to_both_us=capture+resume+through_scan,
                            summed_boot_to_both_us=boot+load+capture+resume+through_scan,
                            elapsed_capture_to_both_us=(checked-saving)/1000,
                            elapsed_boot_to_both_us=(checked-opened)/1000,
                            before=before, after=after, template_blocks_kib=size,
                            both_pss_kib=both, page_mode=info.get("page_mode"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=int, nargs="+", default=[32, 256, 1024])
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--kernels", nargs="+", choices=("fast", "ubuntu"), default=["fast"])
    parser.add_argument("--modes", nargs="+", choices=("file", "memory", "sealed"),
                        default=["file", "memory", "sealed"])
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--preparation", nargs="+", choices=("lazy", "adaptive", "prefetch", "populate"),
                        default=["lazy"],
                        help="use demand faults, read-ahead, explicit prefetch, or also populate initial RAM")
    parser.add_argument("--workers", type=int, choices=range(1,33), default=4)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/seed-ram.json")
    args = parser.parse_args()
    if not (1 <= min(args.cpus) <= max(args.cpus) <= 32 and 1 <= min(args.mib)
            <= max(args.mib) <= 32768 and args.rounds >= 1 and all(len(set(s)) == len(s)
            for s in (args.cpus, args.mib, args.kernels, args.modes, args.preparation))):
        parser.error("choose 1..32 vCPUs, 1..32768 MiB, unique cases and positive rounds")
    artifacts = ["../bench/seed_ram.py", "../bench/capacity.py", "../bench/working_set.py",
                 "../bloodbox.py", "vmlinux-smp", "python.sqfs"]
    if "ubuntu" in args.kernels:
        artifacts.extend("kernels/ubuntu/"+s for s in ("vmlinuz", "initrd"))
    run = Run(args.output, artifacts, __doc__)
    for mib in args.mib:
        ram = max(512, mib*2)
        digests = [expected(mib, code) for code in b"ABC"]
        for kernel in args.kernels:
            for cpus in args.cpus:
                cases = list(product(args.preparation, args.modes))
                rows = {case: [] for case in cases}
                for i in range(-1, args.rounds):
                    pivot = i % len(cases)
                    order = cases[pivot:] + cases[:pivot]
                    if i // len(order) % 2:
                        order.reverse()
                    for j, (preparation, mode) in enumerate(order):
                        row = sample(kernel, cpus, ram, mib, mode, digests, preparation, args.workers)
                        if i >= 0:
                            rows[preparation,mode].append(dict(pair=i, position=j, **row))
                    print(f"{kernel} {cpus} vCPU {mib} MiB {len(order)} cases round {i+1}/{args.rounds}",
                          flush=True)
                for (preparation,mode), samples in rows.items():
                    run.record("live-heap", samples, cpus=cpus, kernel=kernel, memory_mib=ram,
                               heap_mib=mib, storage=mode, preparation=preparation,
                               workers=args.workers, digests=dict(zip("ABC", digests)))
    run.finish()


if __name__ == "__main__":
    main()
