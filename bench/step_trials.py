#!/usr/bin/env python3
"""Time a complete mixed evaluation through rollback on one marked worker.

All variants run the same steps on the same VM and check the same outputs.
Legacy batches issue distinct guest requests and then rewind. Standalone
dry runs preserve the caller's current state with a private mark. Dedicated
workers can return directly to the mark prepared at checkout. Only the
timed calls differ. The harness holds exclusive access to one idle worker.
"""
import argparse
from pathlib import Path
import random
import time

from measure import Box, ROOT, Run, cpu_clock, pss, require, timed
from steps import plan


def verify(results, expected):
    require(len(results) == len(expected), "group was truncated")
    for r, text in zip(results, expected):
        require(r["ok"] and r["stdout"] == text and not r["stderr"] and not r["timed_out"] and
                not r["stdout_truncated"] and not r["stderr_truncated"], r)


def restored(vm):
    r = vm.checked("shell", source='test "$n" = original && test -z "$v" && test -z "$(ls -A)"')
    require(not r["stdout"] and not r["stderr"], r)
    vm.rewind()


def benchmark(run, image, kernel, rounds, workload):
    begin = time.perf_counter_ns()
    with Box(image, kernel=kernel, memory=256 if kernel else 64, transport="shared") as source:
        source.checked("shell", source="n=original; unset v")
        seed = source.template(storage="file")
    with seed:
        setup, pool = timed(seed.rollouts, 1, language="steps")
    with pool:
        # No concurrent tasks use this pool. Borrow its single worker for
        # process clocks and to measure standalone calls on identical RAM.
        vm = pool._idle[0]
        cpu = cpu_clock(vm.process.pid)
        opts = dict(image=image, kernel=kernel or "fast", workload=workload)
        run.record("checkout", [dict(checkout_us=setup, total_us=(time.perf_counter_ns()-begin)/1000,
                                     pss_kib=pss(vm))], **opts)
        samples = {k:[] for k in ("batch+rewind","standalone","worker-json","worker")}
        order = list(samples)
        rng = random.Random(2466)
        restored(vm)
        for i in range(-2, rounds):
            tasks, expected = zip(*plan(workload, i+1000))
            rng.shuffle(order)
            for position, api in enumerate(order):
                vm._rpc.compact_enabled = api != "worker-json"
                exits = vm.metrics()["vcpu"]["io_exits"]
                clock = cpu()
                start = time.perf_counter_ns()
                if api == "batch+rewind":
                    outcome = pool.steps(tasks)
                    rows, reset = outcome.replies, outcome.rewind_us
                else:
                    reply = (vm.trial(tasks, language="steps") if api == "standalone"
                             else pool.run(tasks))
                    require(reply["ok"] and reply["rolled_back"], reply)
                    rows, reset = reply["results"], reply["rewind_us"]
                dt = (time.perf_counter_ns()-start)/1000
                used = (cpu()-clock)/1000
                count = vm.metrics()["vcpu"]["io_exits"] - exits
                verify(rows, expected)
                restored(vm)
                if i >= 0:
                    samples[api].append(dict(round=i, order=position, steps=len(rows), wall_us=dt,
                                             per_step_us=dt/len(rows), cpu_us=used,
                                             rewind_us=reset, io_exits=count))
        for name, rows in samples.items():
            run.record("trial-steps", rows, **opts, api=name)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=48, type=int)
    p.add_argument("--stock", action="store_true")
    p.add_argument("--images", nargs="+", choices=("alpine","ubuntu"), default=["alpine","ubuntu"])
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/step-trials.json")
    args = p.parse_args()
    if not 1 <= args.rounds <= 4096:
        p.error("use 1–4096 rounds")
    files = [f"{image}.sqfs" for image in args.images]
    if args.stock:
        files += ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"]
    run = Run(args.output, files+["../bench/step_trials.py","../bench/steps.py","../sdk/channel.py",
                                  "../sdk/rollouts.py","../bloodbox.py"], __doc__)
    for kernel in ([None,"ubuntu"] if args.stock else [None]):
        for image in args.images:
            for workload in ("files8","files64","cells","repair"):
                benchmark(run, image, kernel, args.rounds, workload)
    run.finish()


if __name__ == "__main__":
    main()
