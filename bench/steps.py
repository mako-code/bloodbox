#!/usr/bin/env python3
"""Compare individual SDK calls, pipelined host calls and one mixed guest request."""
import argparse
from pathlib import Path
import random
import time

from measure import Box, ROOT, Run, cpu_clock, require


def plan(kind, seq):
    if kind == "repair":
        before = f"echo $(( $1 - $2 + {seq} ))\n"
        after = before.replace(" - ", " + ")
        return [
            (dict(op="write", path="test.sh", data=before), ""),
            (dict(op="read", path="test.sh"), before),
            (dict(op="exec", cmd="sh test.sh 7 3"), f"{4+seq}\n"),
            (dict(op="write", path="test.sh", data=after), ""),
            (dict(op="read", path="test.sh"), after),
            (dict(op="exec", cmd="sh test.sh 7 3"), f"{10+seq}\n"),
        ]
    result = []
    for i in range(32 if kind == "files64" else 4):
        path = f"x-{i}"
        text = f"item {seq} {i}\n" + "abcdefgh"*12
        result.append((dict(op="write", path=path, data=text), ""))
        if kind == "cells":
            result.append((dict(op="shell", source=f"read v <{path}; printf %s \"$v\""), f"item {seq} {i}"))
        result.append((dict(op="read", path=path), text))
    return result


def perform(vm, api, requests, atomic):
    if api == "individual":
        def issue():
            return [vm.call(**r) for r in requests]
        if atomic:
            with vm.attempt() as mark:
                replies = issue()
                if all(r["ok"] for r in replies):
                    mark.commit()
                return replies
        return issue()
    if api == "batch":
        return vm.batch(requests, atomic=atomic)
    group = vm.run_steps(requests, atomic=atomic)
    require(group["ok"] and not group["rolled_back"], group)
    return group["results"]


def measure(report, image, kernel, rounds, transport, modes, compare_encoding):
    rng = random.Random(1682)
    for work in ("files8", "files64", "repair", "cells"):
        for atomic in modes:
            cases = ["individual", "batch", "run_steps"]
            if compare_encoding:
                cases.append("run_steps_json")
            samples = {api: [] for api in cases}
            with Box(image, kernel=kernel, memory=512 if kernel else 64, transport=transport) as vm:
                cpu = cpu_clock(vm.process.pid)
                for seq in range(-2, rounds):
                    rng.shuffle(cases)
                    for order, api in enumerate(cases):
                        # Every run must change the files. Keep the same number
                        # of digits for all variants in a given round.
                        requests, expected = zip(*plan(work, 10*(seq+3)+order))
                        if compare_encoding:
                            vm._rpc.compact_enabled = api != "run_steps_json"
                        exits = vm.metrics()["vcpu"]["io_exits"]
                        start_cpu = cpu()
                        start = time.monotonic_ns()
                        results = perform(vm, api, requests, atomic)
                        took = (time.monotonic_ns()-start)/1000
                        used = (cpu()-start_cpu)/1000
                        count = vm.metrics()["vcpu"]["io_exits"] - exits
                        require(len(results) == len(requests), "incomplete step replies")
                        for output, value in zip(results, expected):
                            require(output["ok"] and output["stdout"] == value and not output["stderr"]
                                    and not output["timed_out"] and not output["stdout_truncated"], output)
                        if seq >= 0:
                            samples[api].append(dict(seq=seq, order=order, wall_us=took, cpu_us=used,
                                                     per_step_us=took/len(results), io_exits=count))
            for api, values in samples.items():
                report.record("steps", values, image=image, kernel=kernel or "compact", workload=work,
                              transport=transport, atomic=atomic, api=api, steps=len(requests))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=["alpine","ubuntu"], default=["alpine","ubuntu"])
    parser.add_argument("--rounds", type=int, default=64)
    parser.add_argument("--transport", choices=["shared","pipe"], default="shared")
    parser.add_argument("--mode", choices=["direct","atomic","both"], default="both")
    parser.add_argument("--stock", action="store_true", help="also measure the distribution kernel")
    parser.add_argument("--compare-encoding", action="store_true",
                        help="also use the shared transport with compact frames disabled")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/steps.json")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("use positive rounds")
    if args.compare_encoding and args.transport != "shared":
        parser.error("--compare-encoding requires --transport shared")
    inputs = ["../bench/steps.py","../bloodbox.py","../sdk/channel.py","../sdk/jobs.py",
              *[image+".sqfs" for image in args.images]]
    if args.stock:
        inputs.extend(["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"])
    report = Run(args.output, inputs, __doc__)
    modes = {"direct":[False], "atomic":[True], "both":[False,True]}[args.mode]
    for kernel in ([None,"ubuntu"] if args.stock else [None]):
        for image in args.images:
            measure(report, image, kernel, args.rounds, args.transport, modes, args.compare_encoding)
    report.finish()


if __name__ == "__main__":
    main()
