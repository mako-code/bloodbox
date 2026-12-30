#!/usr/bin/env python3
"""First Python result and first exception in a clean KVM session.

Each iteration starts a separate VM. A ping establishes a guest boundary
before the first Python call. Measure through the first correct result,
then exercise a failing cell, a new cell and a disposable fork. The caller
can compare a trusted older controller with identical images and initrd.
The first-and-exception metric adds both calls, excluding boot and the
intervening PSS read. Finally time a new Python process in the warm VM.
With several images, rotate the first image every round.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import re
import time

from launch import version
from measure import Box, ROOT, Run, pss, require, timed
import bloodbox


def session(path, kernel, image):
    root = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        begin = time.perf_counter_ns()
        with Box(image, memory=512 if kernel else 128, kernel=kernel) as vm:
            vm.checked("ping")
            ready = time.perf_counter_ns()
            first = vm.python("answer = 42; print(answer)")
            end = time.perf_counter_ns()
            require(first["ok"] and first["running"] and first["stdout"] == "42\n"
                    and not first["stderr"], first)
            footprint = pss(vm)
            failed, r = timed(vm.python, "raise ValueError('controlled failure')")
            require(not r["ok"] and r["code"] == 1 and r["running"] and "Traceback" in r["stderr"]
                    and "ValueError: controlled failure" in r["stderr"] and not r["timed_out"], r)
            child, r = timed(vm.python, "answer = 7; print(answer)", forked=True)
            require(r["ok"] and r["running"] and r["stdout"] == "7\n", r)
            next_call, r = timed(vm.python, "print(answer)")
            require(r["ok"] and r["running"] and r["stdout"] == "42\n" and not r["stderr"], r)
            final = pss(vm)
            vm.cell_close()
            fresh, r = timed(vm.exec, ["python3", "-c", "import json; print(json.dumps([6*7]))"])
            require(r["ok"] and r["stdout"] == "[42]\n" and not r["stderr"], r)
            start = (end-ready)/1000
            return dict(ready_us=(ready-begin)/1000, first_us=start, through_first_us=(end-begin)/1000,
                        exception_us=failed, first_and_exception_us=start+failed,
                        fork_us=child, next_us=next_call, pss_kib=footprint, final_pss_kib=final,
                        fresh_json_us=fresh)
    finally:
        bloodbox.ROOT = root


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds", default=12, type=int)
    p.add_argument("--baseline", help="trusted earlier VMM filename under build/")
    p.add_argument("--images", nargs="+", default=["python"])
    p.add_argument("--stock", action="store_true")
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/cell-start.json")
    args = p.parse_args()
    if not 1 <= args.rounds <= 256:
        p.error("use 1–256 rounds")
    if len(set(args.images)) != len(args.images) or not all(
            re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) for name in args.images):
        p.error("specify unique installed image names")
    files = ["libbbchannel.so", "vmlinux", "initrd"]
    assets = {name:name + (".erofs" if name.endswith("-dax") else ".sqfs")
              for name in args.images}
    files.extend(assets.values())
    if any(name.endswith("-dax") for name in args.images):
        if args.stock:
            p.error("DAX images require the direct kernel")
        files.append("vmlinux-direct")
    if args.stock:
        files += ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"]
    binaries = ["bloodbox"]
    if args.baseline:
        if Path(args.baseline).name != args.baseline or args.baseline == "bloodbox":
            p.error("specify a separate trusted build filename")
        binaries.append(args.baseline)
    run = Run(args.output, files + binaries[1:] + ["../bench/cell_start.py","../bloodbox.py"], __doc__)
    with ExitStack() as stack:
        roots = {v:stack.enter_context(version(v, files)) for v in binaries}
        for kernel in ([None,"ubuntu"] if args.stock else [None]):
            combinations = [(v, image) for v in binaries for image in args.images]
            samples = {pair:[] for pair in combinations}
            for n in range(args.rounds):
                offset = n % len(combinations)
                order = combinations[offset:] + combinations[:offset]
                for i, (v, image) in enumerate(order):
                    samples[v, image].append(dict(session(roots[v], kernel, image), round=n, order=i))
            for (v, image), rows in samples.items():
                run.record("python-start", rows, kernel=kernel or "fast", binary=v,
                           image=image, image_kib=(roots[v]/"build"/assets[image]).stat().st_size/1024)
    run.finish()


if __name__ == "__main__":
    main()
