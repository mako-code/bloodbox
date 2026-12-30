"""Checked fork comparison with Zeroboot's local test-exec command.

Both sides start from a live Python interpreter, 1 vCPU and 128 MiB. Record
instrumented setup, fork-to-output, and client wall time separately. No server
or external API. The reference guest has no network and runs as uid 1000.
"""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import time

from firecracker_bench import firecracker
from measure import Box, ROOT, Run, require, timed

VERSION = "d97720e32e320d37b04e268fdfb53bbaf8a8366f"
STOCK = ROOT / ".tools/zeroboot/target/release/zeroboot"
ADAPTED = ROOT / ".tools/zeroboot-compat/target/release/zeroboot"
PREP = "print(sum(range(1000)))"
MEMORY = 128


def create_fixture(work, fc):
    # Populate an offline, disposable ext4 disk without a privileged mount.
    root = work / "root"
    (work / "firecracker").symlink_to(fc)
    sp.run(["unsquashfs", "-processors", "4", "-no-xattrs", "-d", root,
            ROOT / "build/python.sqfs"], check=True, stdout=sp.DEVNULL)
    sp.run(["musl-gcc", "-static", "-Os", "-s", "-Wall", "-Wextra", "-Werror",
            "-o", root / "init", ROOT / "bench/zeroboot_init.c"], check=True)
    disk = work / "rootfs.ext4"
    sp.run(["mke2fs", "-q", "-t", "ext4", "-F", "-b", "4096", "-d", root,
            disk, "65536"], check=True)
    # This host's restored CPU lacks the supervisor state required by XSAVES.
    # Linux noxsaves keeps XSAVE and AVX enabled.
    env = dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"])
    return timed(sp.run, [STOCK, "template", ROOT / "build/vmlinux-storage", disk, work,
                          "3", "/init noxsaves", str(MEMORY)], check=True, env=env,
                 timeout=60, capture_output=True)[0]


def check_zeroboot(binary, work, n):
    wall, cp = timed(sp.run, [binary, "test-exec", work, f"print(sum(range({n})))"],
                     capture_output=True, text=True, timeout=10)
    if cp.returncode:
        raise RuntimeError(cp.stderr.splitlines()[-1])
    require(cp.stdout.strip().splitlines() ==
            ["=== Output ===", str(n * (n - 1) // 2), "ZEROBOOT_DONE"], cp.stdout[:500])
    def value(label, unit):
        return float(re.search(fr"{label} time: ([0-9.]+){unit}", cp.stderr)[1])
    return dict(n=n, setup_us=value("Fork", "µs"), execution_us=value("Exec", "ms") * 1000,
                fork_to_output_us=value("Total", "ms") * 1000, cli_wall_us=wall)


def check_box(seed, n):
    source = f"print(sum(range({n})))"
    before = time.perf_counter_ns()
    with seed.branch() as vm:
        ready = time.perf_counter_ns()
        response = vm.python(source)
        after = time.perf_counter_ns()
        require(response["ok"] and not response["stderr"]
                and response["stdout"] == f"{n * (n - 1) // 2}\n", response)
        info = vm.info()
    return dict(n=n, setup_us=info["setup_us"], hint_us=info["hint_us"],
                hint_pages=info["hint_pages"], sdk_branch_us=(ready-before)/1000,
                execution_us=(after-ready)/1000, fork_to_output_us=(after-before)/1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=50)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/branch.json")
    parser.add_argument("--compat", action="store_true", help="allow the separate parser build")
    args = parser.parse_args()
    require(1 <= args.rounds <= 10000, "invalid rounds")
    fc = firecracker("1.12.0")
    artifacts = ["vmlinux-storage", "python.sqfs", "../bench/zeroboot_init.c",
                 os.path.relpath(STOCK, ROOT/"build"), os.path.relpath(fc, ROOT/"build")]
    if args.compat:
        artifacts.append(os.path.relpath(ADAPTED, ROOT/"build"))
    report = Run(args.output, artifacts, __doc__)
    report.data.update(zeroboot_revision=VERSION, firecracker="1.12.0", kernel_arg="noxsaves",
                       memory_mib=MEMORY, cpu_count=1,
                       comparison="Zeroboot internal fork to output excludes snapshot preload. "
                       "Bloodbox includes VMM process launch, lockdown, info and SDK call.")
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT/"build", prefix="zb-")))
        zb_setup = create_fixture(work, fc)
        binary = STOCK
        try:
            check_zeroboot(STOCK, work, 1054)
        except RuntimeError as err:
            report.data["stock_error"] = str(err)
            report.save()
            if "cannot detect vmstate layout" not in str(err) or not args.compat:
                raise
            binary = ADAPTED
            check_zeroboot(binary, work, 1054)
        config = "zeroboot" if binary == STOCK else "zeroboot-compat"
        source = stack.enter_context(Box("python", memory=MEMORY))
        require(source.python(PREP)["stdout"] == "499500\n", "Python did not initialize")
        variants = {config: (zb_setup, None)}
        for name, options in [
            ("bloodbox", {}),
            ("bloodbox-coarse", dict(warmup=PREP, warmup_op="python", precise=False)),
            ("bloodbox-trained", dict(warmup=PREP, warmup_op="python")),
        ]:
            setup, seed = timed(source.template, **options)
            stack.enter_context(seed)
            variants[name] = setup, seed
            check_box(seed, 1054)
        results = {name: [] for name in variants}
        for i in range(args.rounds):
            order = list(variants)
            order = order[i % len(order):] + order[:i % len(order)]
            n = 1200 + i
            for name in order:
                seed = variants[name][1]
                row = check_box(seed, n) if seed else check_zeroboot(binary, work, n)
                results[name].append(row)
        for name, rows in results.items():
            report.record(name, rows, template_us=variants[name][0],
                          preparation="live interpreter" if variants[name][1] else "includes boot and fixed 3s delay")
    report.finish()


if __name__ == "__main__":
    main()
