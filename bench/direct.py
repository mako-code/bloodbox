"""Fresh compressed and direct images, immutable working sets and live branches.

Both modes use the same userspace and memory budget. First command includes
controller/KVM creation. Second and third launches still start a fresh guest
process. Density counts whole VMM PSS including mapped image bytes after a
second run. Optional cgroup v2 deltas include the harness and may omit file
cache already charged to another group. Host file caches are warm throughout.
All times are in microseconds. The reported storage is per input file.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time

from density import cpu, group, memory
from measure import Box, ROOT, Run, guest, require, timed
from prefetch import TASKS

CELLS = {
    "node": ("javascript", "n=40; console.log(n)", "console.log(n+=2)"),
    "python": ("python", "n=40; print(n)", "n+=2; print(n)"),
}


def checked(vm, image):
    _, cmd, expected = TASKS[image]
    r = vm.checked("exec", cmd=cmd, timeout_ms=60000)
    require(r["stdout"] == expected and not r["stderr"] and
            not r["stdout_truncated"] and not r["stderr_truncated"], r)


def validate(vm, direct):
    require(vm.info()["direct"] == direct, "wrong boot mode")
    require(guest(vm, "grep '^oom_kill ' /proc/vmstat") == "oom_kill 0\n", "guest OOM")


def trial(image, direct):
    start = time.perf_counter_ns()
    vm = Box(image+("-dax" if direct else ""), memory=TASKS[image][0])
    try:
        checked(vm, image)
        cold = (time.perf_counter_ns() - start) / 1000
        second = timed(checked, vm, image)[0]
        third = timed(checked, vm, image)[0]
        mem = memory(vm)
        validate(vm, direct)
    finally:
        close = timed(vm.close)[0]
    return dict(cold_us=cold, second_us=second, third_us=third, close_us=close, **mem)


def simultaneous(run, image, direct, count, cgroup):
    rows, guests = [], []
    before = group() if cgroup else {}
    with ExitStack() as stack:
        for index in range(count):
            vm = stack.enter_context(Box(image+("-dax" if direct else ""), memory=TASKS[image][0]))
            guests.append(vm)
            checked(vm, image)
            vm.write("index", str(index))
            checked(vm, image)
            validate(vm, direct)
        ticks = [cpu(vm) for vm in guests]
        time.sleep(0.35)
        for vm, prev in zip(guests, ticks):
            rows.append(dict(**memory(vm), idle_ticks=cpu(vm)-prev))
        after = group() if cgroup else {}
        for index, vm in enumerate(guests):
            require(vm.read("index") == str(index), "workspace changed")
            checked(vm, image)
        average = {k:round((after[k]-v)/count/1024, 2) for k,v in before.items()}
        run.record(image, rows, workload="simultaneous", direct=direct, count=count,
                   memory_mib=TASKS[image][0], whole_group_delta_kib_per_vm=average,
                   group_before=before, group_after=after,
                   average_pss_kib=sum(r["pss_kib"] for r in rows)/count,
                   idle_ticks=sum(r["idle_ticks"] for r in rows))


def branch(run, image, direct, rounds):
    language, initial, command = CELLS[image]

    def step(v, expected):
        r = getattr(v, language)(command)
        require(r["ok"] and r["stdout"] == f"{expected}\n" and not r["stderr"], r)

    with ExitStack() as stack:
        seeds = []
        with Box(image+("-dax" if direct else ""), memory=TASKS[image][0]) as source:
            r = getattr(source, language)(initial)
            require(r["ok"] and r["stdout"] == "40\n", r)
            for opts in ({}, dict(warmup=command, warmup_op=language)):
                elapsed, seed = timed(source.template, **opts)
                seeds.append((elapsed, stack.enter_context(seed)))
            step(source, 42)
        samples = [[], []]
        for i in range(rounds+1):
            for k in (i%2, (i+1)%2):
                start, vm = timed(seeds[k][1].branch)
                with vm:
                    first = timed(step, vm, 42)[0]
                    repeat = timed(step, vm, 44)[0]
                    info = vm.info()
                    mem = memory(vm)
                    validate(vm, direct)
                    if i:
                        samples[k].append(dict(create_us=start, first_us=first, ready_us=start+first,
                                               repeat_us=repeat, hint_pages=info["hint_pages"],
                                               direct_hint_kib=info["direct_hint_kib"], **mem))
        for k, rows in enumerate(samples):
            run.record(image, rows, workload="resident", direct=direct, trained=bool(k),
                       memory_mib=TASKS[image][0], prepare_template_us=seeds[k][0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--count", type=int, default=32)
    parser.add_argument("--images", nargs="+", choices=list(TASKS), default=list(TASKS))
    parser.add_argument("--cgroup", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/direct.json")
    args = parser.parse_args()
    require(args.rounds > 0 and 1 <= args.count <= 256, "need positive rounds and 1-256 VMs")
    artifacts = ["vmlinux-direct", *(i+s for i in args.images for s in (".sqfs", "-dax.erofs"))]
    run = Run(args.output, artifacts, __doc__)
    for index, image in enumerate(args.images):
        order = (False, True)[::(-1)**index]
        samples = {direct:[] for direct in order}
        for i in range(args.rounds+1):
            for direct in order[::(-1)**i]:
                row = trial(image, direct)
                if i:
                    samples[direct].append(row)
        for direct in order:
            file = ROOT/"build"/(image+("-dax.erofs" if direct else ".sqfs"))
            run.record(image, samples[direct], workload="fresh", direct=direct,
                       memory_mib=TASKS[image][0], image_bytes=file.stat().st_size)
        for direct in order:
            simultaneous(run, image, direct, args.count, args.cgroup)
        if image in CELLS:
            for direct in order:
                branch(run, image, direct, args.rounds)
    run.finish()


if __name__ == "__main__":
    main()
