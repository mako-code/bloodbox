#!/usr/bin/env python3
"""Paired latency and process CPU measurements for local agent requests."""
import argparse
import random
import time

from measure import Box, ROOT, Run, cpu_clock, pss, require, stats
from workload import STEPS


def workloads(vm, image):
    def checked(op, expected, **kwargs):
        response = vm.checked(op, **kwargs)
        require(response["stdout"] == expected and not response["stderr"]
                and not response["stdout_truncated"] and not response["stderr_truncated"]
                and not response["timed_out"], (op, response))

    def coding():
        for cmd, expected in STEPS:
            checked("exec", expected, cmd=cmd)

    if image == "python":
        return {"python": lambda: checked("python", "ready", source="print('ready', end='')")}
    if image == "node":
        return {"javascript": lambda: checked("javascript", "ready",
                                             source="process.stdout.write('ready')")}
    payload = "f" * 128
    vm.write("label", payload)
    return {
        "ping": lambda: checked("ping", ""),
        "read": lambda: require(vm.read("label") == payload, "file contents"),
        "write": lambda: checked("write", "", path="label", data=payload),
        "exec": lambda: checked("exec", "ready", cmd="printf ready"),
        "coding": coding,
        "shell": lambda: checked("shell", "ready", source="printf ready"),
    }


def compare(run, image, kernel, rounds, calls):
    with Box(image, kernel=kernel, memory=512 if kernel else 128, transport="shared") as vm:
        cpu = cpu_clock(vm.process.pid)
        jobs = workloads(vm, image)
        samples = {(name, compact): [] for name in jobs for compact in (False, True)}
        for i in range(rounds):
            order = list(jobs.items())
            random.Random(i + 1603).shuffle(order)
            for name, fn in order:
                n = calls if name != "coding" else max(1, calls // len(STEPS))
                for position, mode in enumerate((True, False) if i % 2 else (False, True)):
                    vm._rpc.compact_enabled = mode
                    for _ in range(3):
                        fn()
                    elapsed = []
                    start = cpu()
                    for _ in range(n):
                        at = time.perf_counter_ns()
                        fn()
                        elapsed.append(round((time.perf_counter_ns() - at) / 1000, 3))
                    used = cpu() - start
                    if name == "write":
                        require(vm.read("label") == "f" * 128, "write verification")
                    distribution = stats(elapsed)
                    samples[name, mode].append(dict(round=i, position=position,
                        median_us=distribution["median"], p95_us=distribution["p95"],
                        cpu_per_call_us=used / n / 1000, pss_kib=pss(vm), latency=elapsed))
        for (name, compact), group in samples.items():
            latencies = [us for row in group for us in row["latency"]]
            run.record(name, group, image=image, kernel=kernel or "fast", memory_mib=vm.memory,
                       protocol="compact" if compact else "json", calls_per_round=len(group[0]["latency"]),
                       all_calls_us=stats(latencies))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", type=int, default=20)
    p.add_argument("--calls", type=int, default=200)
    p.add_argument("--stock", action="store_true", help="also measure the Ubuntu kernel")
    p.add_argument("--output", default=ROOT/"bench/results/short-calls.json")
    args = p.parse_args()
    if min(args.rounds, args.calls) < 1:
        p.error("positive round and call counts required")
    images = ["alpine", "ubuntu", "python", "node"]
    artifacts = [f"{i}.sqfs" for i in images]
    if args.stock:
        artifacts.extend(["kernels/ubuntu/vmlinuz", "kernels/ubuntu/initrd"])
    run = Run(args.output, artifacts,
              "Paired compact and JSON requests over the same shared channel and VM. "
              "Three warmups per block. Coding uses five separate shell commands. "
              "CPU is process time of controller and VMM in microseconds per checked operation. "
              "Each latency includes result validation. Every measured call is retained in µs.")
    for kernel in ([None, "ubuntu"] if args.stock else [None]):
        for image in images:
            compare(run, image, kernel, args.rounds, args.calls)
    run.finish()


if __name__ == "__main__":
    main()
