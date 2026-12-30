#!/usr/bin/env python3
"""Verify first programs and measure RAM faults, startup and the next five-command repair.

Use --baseline NAME for a paired run against a trusted earlier Linux VMM
saved under build/. Each side gets identical copies of the SDK, initrd,
kernel, page policy and images. Alternate which version runs first.
"""
import argparse
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import random
import shutil
import tempfile
import time

from measure import Box, ROOT, Run, pss, require
from pages import allocator
from task_workload import task
from workload import STEPS
import bloodbox


IMAGES = ("alpine", "ubuntu", "python", "node", "gcc", "node-dax")


def image_name(image):
    return image if image in ("alpine", "ubuntu") else "task-" + image


@contextmanager
def version(vmm, files):
    # Keep build/bloodbox in place. Only immutable inputs are linked, and
    # both versions run with their own completely empty state directory.
    with tempfile.TemporaryDirectory(prefix=".launch-", dir=ROOT/"build") as directory:
        path = Path(directory)
        (path/"state").mkdir(mode=0o700)
        (path/"build").mkdir(mode=0o700)
        shutil.copy2(ROOT/"build"/vmm, path/"build/bloodbox")
        for f in files:
            rel = Path(f)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"expected a relative build input, got {f}")
            target = path/"build"/rel
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.link(ROOT/"build"/rel, target)
        yield path


def attempt(path, image, mode, seq, order):
    ram = 64 if image in ("alpine", "ubuntu") else 256
    steps = STEPS if ram == 64 else task(image.split("-")[0], seq + 1).steps
    status = allocator()
    before = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        begin = time.perf_counter_ns()
        with Box(image_name(image), memory=ram, page_policy=mode) as vm:
            def execute(pair):
                result = vm.checked("exec", cmd=pair[0], timeout_ms=30000)
                require(result["stdout"] == pair[1] and not result["stderr"]
                        and not result["stdout_truncated"] and not result["stderr_truncated"], result)
            execute(steps[0])
            first = (time.perf_counter_ns() - begin)/1000
            info = vm.info()
            require(mode == "auto" or mode == info["page_policy"], info)
            metrics = vm.metrics()
            path = Path(f"/proc/{vm.process.pid}/status")
            peak = int(next(l.split()[1] for l in path.read_text().splitlines() if l.startswith("VmHWM:")))
            sample = dict(seq=seq, order=order, allocator=status, policy=info["page_policy"],
                          first_us=first, peak_rss_kib=peak, first_pss_kib=pss(vm),
                          launch_hint_us=info.get("launch_hint_us", 0),
                          launch_hint_kib=info.get("launch_hint_kib", 0),
                          cpu_us=metrics["cpu_us"], faults=metrics.get("vcpu", {}).get("pf_fixed"))
            for step in steps[1:]:
                execute(step)
            start = time.perf_counter_ns()
            for step in steps:
                execute(step)
            sample["warm_us"] = (time.perf_counter_ns() - start)/1000
            sample["final_pss_kib"] = pss(vm)
            require(vm.info().get("launch_hint_us", 0) == sample["launch_hint_us"],
                    "unexpected repeated launch hint")
            return sample
    finally:
        bloodbox.ROOT = before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=IMAGES, default=list(IMAGES))
    parser.add_argument("--modes", nargs="+", choices=("auto", "small", "huge"), default=["small", "auto"])
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--baseline", help="trusted earlier VMM relative to build/")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/launch.json")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 1000:
        parser.error("use 1–1000 rounds")
    files = ["libbbchannel.so", "initrd", "vmlinux"]
    if any(im.endswith("-dax") for im in args.images):
        files.append("vmlinux-direct")
    for image in set(args.images):
        files.append(image_name(image) + (".erofs" if image.endswith("-dax") else ".sqfs"))
    choices = {"current": "bloodbox"}
    if args.baseline:
        source = (ROOT/"build"/args.baseline).resolve()
        if not source.is_relative_to(ROOT/"build") or not source.is_file():
            parser.error("--baseline must point to a trusted binary under build/")
        choices["previous"] = str(source.relative_to(ROOT/"build"))
    run = Run(args.output, [*files, *choices.values(), "../bench/launch.py", "../bench/pages.py",
                            "../bench/task_workload.py", "../bench/workload.py", "../bloodbox.py"], __doc__)
    rng = random.Random(755)
    with ExitStack() as stack:
        paths = {key: stack.enter_context(version(binary, files)) for key, binary in choices.items()}
        for mode in args.modes:
            for image in args.images:
                samples = {key: [] for key in paths}
                keys = list(paths)
                for seq in range(args.rounds):
                    if seq % 2:
                        keys.reverse()
                    else:
                        rng.shuffle(keys)
                    for order, k in enumerate(keys):
                        samples[k].append(attempt(paths[k], image, mode, seq, order))
                for key in paths:
                    run.record("first-program", samples[key], image=image, page_policy=mode, version=key)
    run.finish()


if __name__ == "__main__":
    main()
