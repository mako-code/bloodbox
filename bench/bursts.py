#!/usr/bin/env python3
"""Check short file-call bursts with first-reply, throughput, CPU and idle measurements.

Each block begins with a metrics request to park the machine. CPU includes
the controller and all VMM threads. Report both the time through the last
reply and a conservative total including the final metrics barrier.
"""
import argparse
from collections import defaultdict
import math
from pathlib import Path
import random
import statistics
import time

from measure import Box, Run, cpu_clock, require, pss, ROOT


def run_one(image, interval, jobs, args, index, position):
    start = time.perf_counter_ns()
    with Box(image, transport="shared", burst_us=interval) as vm:
        require(vm.info()["burst_us"] == interval, "wrong handoff interval")
        require(vm.exec("printf ready")["stdout"] == "ready", "guest startup")
        first_result = (time.perf_counter_ns()-start)/1000
        payload = "π" * 64
        vm.write("label", payload)
        cpu = cpu_clock(vm.process.pid)
        results = []
        generation = 0
        for job, length in jobs:
            samples = []
            used = total_cpu = 0
            exits = 0
            expected = vm.read("label")
            for block in range(max(1, args.calls // length)):
                generation += 1
                before = vm.metrics()["vcpu"]["io_exits"]
                start = cpu()
                for i in range(length):
                    now = time.perf_counter_ns()
                    if job == "ping":
                        require(vm.call("ping")["ok"], "ping")
                    elif job == "read" or (job == "mixed" and i%2):
                        require(vm.read("label") == expected, "read")
                    elif job == "batch":
                        replies = vm.batch([dict(op="read", path="label") for _ in range(16)])
                        require(len(replies) == 16 and all(
                            r["ok"] and r["stdout"] == expected for r in replies), "batch")
                    else:
                        expected = f"{generation}-{i}" + payload
                        vm.write("label", expected)
                    samples.append(round((time.perf_counter_ns()-now)/1000, 3))
                used += cpu() - start
                exits += vm.metrics()["vcpu"]["io_exits"] - before
                total_cpu += cpu() - start
                require(vm.read("label") == expected, "post-read")
            later = [v for i,v in enumerate(samples) if i % length]
            ordered = sorted(samples)
            row = dict(round=index, position=position, job=job, length=length, first_result_us=first_result,
                       first_us=statistics.median(samples[::length]), median_us=statistics.median(samples),
                       p95_us=ordered[math.ceil(.95*len(samples))-1], p99_us=ordered[math.ceil(.99*len(samples))-1],
                       cpu_us=used/1000/len(samples), cpu_through_metrics_us=total_cpu/1000/len(samples),
                       io_exits=exits, count=len(samples), pss_kib=pss(vm))
            if later:
                row["later_us"] = statistics.median(later)
            if args.raw:
                row["wall_us"] = samples
            results.append(row)
        # Idle must not need a request to stop the vCPU. Check non-controller clock.
        pid = vm.process.pid
        def ticks():
            return sum(map(int, Path(f"/proc/{pid}/stat").read_text().split()[13:15]))
        for _ in range(20):
            vm.read("label")
        time.sleep(.015)
        idle = ticks()
        time.sleep(.1)
        idle = ticks()-idle
        require(idle == 0, f"idle cpu ticks {idle}")
        for sample in results:
            sample["idle_ticks"] = idle
        return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=4, type=int)
    p.add_argument("--calls", default=512, type=int)
    p.add_argument("--images", nargs="+", choices=["alpine","ubuntu"], default=["alpine","ubuntu"])
    p.add_argument("--intervals", nargs="+", type=int, default=[0,32,64,128])
    p.add_argument("--lengths", nargs="+", type=int, default=[8,256])
    p.add_argument("--jobs", nargs="+", choices=["ping","read","write","mixed","batch"],
                   default=["ping","read","write","mixed"])
    p.add_argument("--raw", action="store_true", help="retain every call's wall time")
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/bursts.json")
    args = p.parse_args()
    if args.rounds < 1 or args.calls < 1 or min(args.lengths) < 1 or max(args.lengths) > args.calls:
        p.error("positive rounds and calls, with each burst length in 1..calls, are required")
    if min(args.intervals) < 0 or max(args.intervals) > 128:
        p.error("use handoff intervals of 0..128 microseconds")
    rng = random.Random(1999)
    report = Run(args.output, ["../bench/bursts.py","../bloodbox.py","../sdk/channel.py",
                               *[image+".sqfs" for image in args.images]], __doc__)
    groups = defaultdict(list)
    for index in range(args.rounds):
        order = [(image, interval) for image in args.images for interval in args.intervals]
        rng.shuffle(order)
        for position, (image, interval) in enumerate(order):
            jobs = [(name, length) for name in args.jobs for length in args.lengths]
            rng.shuffle(jobs)
            samples = run_one(image, interval, jobs, args, index, position)
            for sample in samples:
                groups[image, interval, sample.pop("job"), sample.pop("length")].append(sample)
            print(f"checked {index+1}/{args.rounds} {image} burst_us={interval}", flush=True)
    for (image, interval, job, length), rows in sorted(groups.items()):
        report.record("burst", rows, image=image, burst_us=interval, job=job, length=length,
                      tools_per_call=16 if job == "batch" else 1)
    report.finish()


if __name__ == "__main__":
    main()
