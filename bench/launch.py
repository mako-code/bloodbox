#!/usr/bin/env python3
"""Measure startup and a checked five-command repair, including the first loop on request.

Use --baseline NAME for a paired run against a trusted earlier Linux VMM
saved under build/. Bloodbox builds share the SDK, initrd, kernel, page
policy and images. With --cloud-hypervisor, interleave a fresh PCI guest
using the same image and commands over the comparison agent's vsock.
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
import firecracker_bench as fc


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


def repairs(vm, execute, steps, sample, first_loop):
    if first_loop:
        start = time.perf_counter_ns()
        for step in steps:
            execute(step)
        sample["first_loop_us"] = (time.perf_counter_ns() - start)/1000
        sample["first_loop_pss_kib"] = pss(vm)
    else:
        for step in steps[1:]:
            execute(step)
    start = time.perf_counter_ns()
    for step in steps:
        execute(step)
    sample["warm_us"] = (time.perf_counter_ns() - start)/1000
    sample["final_pss_kib"] = pss(vm)


def cloud_attempt(ramdisk, image, seq, order):
    status = allocator()
    vm = fc.CloudHypervisor(fc.CH_BINARY, ramdisk, ROOT/f"build/{image}.sqfs", 64)
    # The adapter's boot timer runs through a checked 'printf ready'.
    with fc.launched(vm, False) as first:
        sample = dict(seq=seq, order=order, allocator=status, policy="default",
                      first_us=first, first_pss_kib=pss(vm))

        def execute(pair):
            cmd, expected = pair
            vm.check(b"x", cmd, expected.encode())

        repairs(vm, execute, STEPS, sample, True)
        return sample


def attempt(path, image, mode, seq, order, *, first_loop=False):
    ram = 64 if image in ("alpine", "ubuntu") else 256
    steps = STEPS if ram == 64 else task(image.split("-")[0], seq + 1).steps
    before = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        if first_loop and seq % 4 == 0:
            # Vary the saved guest's page layout. Only touch this version's
            # temporary state, and keep preparing it out of the launch time.
            cache = path / f"state/.boot.{image}.{ram}.1"
            cache.unlink(missing_ok=True)
            with Box(image, memory=ram, page_policy=mode) as vm:
                vm.checked("exec", cmd="true")
            require(cache.is_file(), "missing saved boot state")
        status = allocator()
        begin = time.perf_counter_ns()
        with Box(image_name(image), memory=ram, page_policy=mode) as vm:
            def execute(pair):
                result = vm.checked("exec", cmd=pair[0], timeout_ms=30000)
                require(result["stdout"] == pair[1] and not result["stderr"]
                        and not result["stdout_truncated"] and not result["stderr_truncated"], result)
            execute(("printf ready", "ready") if first_loop else steps[0])
            first = (time.perf_counter_ns() - begin)/1000
            info = vm.info()
            require(mode == "auto" or mode == info["page_policy"], info)
            metrics = vm.metrics()
            proc = Path(f"/proc/{vm.process.pid}/status")
            peak = int(next(l.split()[1] for l in proc.read_text().splitlines() if l.startswith("VmHWM:")))
            sample = dict(seq=seq, order=order, allocator=status, policy=info["page_policy"],
                          first_us=first, peak_rss_kib=peak, first_pss_kib=pss(vm),
                          launch_hint_us=info.get("launch_hint_us", 0),
                          launch_hint_kib=info.get("launch_hint_kib", 0),
                          cpu_us=metrics["cpu_us"], faults=metrics.get("vcpu", {}).get("pf_fixed"))
            repairs(vm, execute, steps, sample, first_loop)
            require(vm.info().get("launch_hint_us", 0) == sample["launch_hint_us"],
                    "unexpected repeated launch hint")
            return sample
    finally:
        bloodbox.ROOT = before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=IMAGES)
    parser.add_argument("--first-loop", action="store_true",
                        help="time the first and second coding loops after printf ready on Alpine and Ubuntu")
    parser.add_argument("--cloud-hypervisor", action="store_true",
                        help="include Cloud Hypervisor with --first-loop and automatic page selection")
    parser.add_argument("--modes", nargs="+", choices=("auto", "small", "huge"))
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--baseline", help="trusted earlier VMM relative to build/")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.cloud_hypervisor and (not args.first_loop or args.modes not in (None, ["auto"])):
        parser.error("--cloud-hypervisor requires --first-loop and --modes auto")
    if args.modes is None:
        args.modes = ["auto"] if args.cloud_hypervisor else ["small", "auto"]
    if args.output is None:
        args.output = ROOT/"bench/results"/("first-loop.json" if args.first_loop else "launch.json")
    if args.images is None:
        args.images = ["alpine", "ubuntu"] if args.first_loop else list(IMAGES)
    if args.first_loop and set(args.images) - {"alpine", "ubuntu"}:
        parser.error("--first-loop requires alpine or ubuntu")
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
    artifacts = [*files, *choices.values(), "../bench/launch.py", "../bench/pages.py",
                 "../bench/task_workload.py", "../bench/workload.py", "../bloodbox.py"]
    if args.cloud_hypervisor:
        if not fc.CH_BINARY.is_file() or not (ROOT/"build/vmlinux-pci").is_file():
            parser.error(f"run make build/vmlinux-pci {fc.CH_BINARY.relative_to(ROOT)} first")
        fc.BUILD.mkdir(parents=True, exist_ok=True)
        ramdisk = fc.initrd()
        artifacts.extend(["vmlinux-pci", "../" + str(fc.CH_BINARY.relative_to(ROOT)),
                          str(ramdisk.relative_to(ROOT/"build")), "../bench/firecracker_bench.py",
                          "../bench/firecracker_init.c"])
    run = Run(args.output, artifacts, __doc__)
    rng = random.Random(755)
    with ExitStack() as stack:
        paths = {key: stack.enter_context(version(binary, files)) for key, binary in choices.items()}
        for mode in args.modes:
            for image in args.images:
                samples = {key: [] for key in paths}
                if args.cloud_hypervisor:
                    samples["cloud-hypervisor"] = []
                keys = list(samples)
                for seq in range(args.rounds):
                    if seq % 2:
                        keys.reverse()
                    else:
                        rng.shuffle(keys)
                    for order, k in enumerate(keys):
                        if k == "cloud-hypervisor":
                            sample = cloud_attempt(ramdisk, image, seq, order)
                        else:
                            sample = attempt(paths[k], image, mode, seq, order, first_loop=args.first_loop)
                        samples[k].append(sample)
                for key, rows in samples.items():
                    policy = "default" if key == "cloud-hypervisor" else mode
                    run.record("first-loop" if args.first_loop else "first-program", rows,
                               image=image, page_policy=policy, version=key)
    run.finish()


if __name__ == "__main__":
    main()
