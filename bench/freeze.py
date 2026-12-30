#!/usr/bin/env python3
"""Verify paused guest writers across forks, partial scheduling and rewind."""
import argparse
from pathlib import Path
import time

from measure import Box, Run, require, timed


WRITER = "while :; do echo a >> events; sleep 0.01; done & wait"


def scheduling(vm):
    task = Path("/proc")/str(vm.process.pid)/"schedstat"
    return [int(x) for x in task.read_text().split()[:2]]


def changed(vm, before):
    job = vm.job(2)
    sample = scheduling(vm)
    start = time.perf_counter_ns()
    resumed = job.resume()
    require(resumed["ok"] and not resumed["paused"], resumed)
    elapsed, _ = timed(vm.advance, 75)
    data = vm.read("events")
    first = len(data) - len(before)
    cpu, wait = [a-b for a, b in zip(scheduling(vm), sample)]
    if not first:
        print("No progress during first slice", round(elapsed / 1000, 3),
              "ms, host execution and run-queue delay (ms)", cpu/1e6, wait/1e6, flush=True)
    retries = 0
    while data == before and retries < 40:
        vm.advance(25)
        data = vm.read("events")
        retries += 1
    completed = time.perf_counter_ns()
    if data == before:
        print(vm.jobs(), vm.exec("cat /proc/uptime; ps -ef; for f in /proc/[0-9]*/wchan; do "
                                 "echo $f; cat $f; done"), flush=True)
    require(data.startswith(before) and len(data) > len(before) and
            data == "a\n" * (len(data)//2), "writer failed to resume")
    return dict(observed_us=(completed-start)/1000, first_slice_us=elapsed,
                first_delta=first, retries=retries, delta=len(data) - len(before),
                main_cpu_us=cpu/1000, main_queued_us=wait/1000)


def check(kernel, cpus, rounds):
    with Box(kernel=kernel, cpus=cpus) as vm:
        with vm.start_job(WRITER, slot=2) as running, vm.start_job("printf done; exit 42", slot=8) as other:
            require(other.wait()["stdout"] == "done", "other slot")
            vm.advance(100)
            samples = []
            for i in range(rounds):
                require(running.pause()["paused"], "job not paused")
                original = vm.read("events")
                require(original, "empty writer")
                vm.advance(25)
                require(vm.read("events") == original, "writer progressed while frozen")
                with vm.fork() as child:
                    require(child.jobs() == vm.jobs(), "process state changed")
                    sample = changed(child, original)
                    child.rewind()
                    require(child.read("events") == original and child.job(2).poll()["paused"],
                            "rewind did not restore paused writer")
                require(vm.read("events") == original and running.poll()["paused"],
                        "child mutated parent")
                parent = changed(vm, original)
                samples.append(dict(**sample, **{"parent_"+k:v for k,v in parent.items()}))
                if i % 32 == 31:
                    print(kernel, cpus, i+1, "pairs", flush=True)
            return samples


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rounds", default=32, type=int)
    cli.add_argument("--kernels", nargs="+", choices=("fast", "ubuntu"), default=["fast","ubuntu"])
    cli.add_argument("--cpus", nargs="+", type=int, default=[1, 4], choices=range(1,33))
    cli.add_argument("--output", default="bench/results/freeze.json")
    a = cli.parse_args()
    if not 1 <= a.rounds <= 4096:
        cli.error("use 1-4096 rounds")
    files = ["../bench/freeze.py", "../bloodbox.py", "alpine.sqfs"]
    if any(n > 1 for n in a.cpus) and "fast" in a.kernels:
        files.append("vmlinux-smp")
    if "ubuntu" in a.kernels:
        files += ["kernels/ubuntu/initrd", "kernels/ubuntu/vmlinuz"]
    report = Run(a.output, files, __doc__)
    for kernel in a.kernels:
        for cpus in a.cpus:
            results = check(None if kernel == "fast" else kernel, cpus, a.rounds)
            report.record("writer", results, kernel=kernel, cpus=cpus,
                          late=sum(r["retries"] > 0 for r in results),
                          parent_late=sum(r["parent_retries"] > 0 for r in results))
    report.finish()


if __name__ == "__main__":
    main()
