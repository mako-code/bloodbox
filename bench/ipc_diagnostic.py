#!/usr/bin/env python3
"""Compare the timed stress-ng sockpair case on three VM configurations.

This diagnostic records *all* failure lines, including any near the timeout.
A reported failure remains a failure regardless of the harness exit status.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time

from firecracker_bench import BUILD, VM, firecracker, initrd, launched, VERSION
from stress import Box, ROOT

CMD = ("cd /tmp && stress-ng --sockpair 1 --epoll 1 --eventfd 1 --sem 1 --sem-procs 2 "
       "--timeout {seconds} --verify --metrics-brief --timestamp")
MEMORY = "grep '^oom_kill ' /proc/vmstat && grep '^MemAvailable:' /proc/meminfo"


@contextmanager
def context(label):
    if label == "firecracker":
        vm = VM(firecracker(), initrd(stress=True), ROOT/"build/stress.sqfs", 1024)
        config = vm.dir / "vm.json"
        files = json.loads(config.read_text())
        files["boot-source"]["kernel_image_path"] = str(ROOT/"build/vmlinux-smp")
        files["machine-config"]["vcpu_count"] = 8
        config.write_text(json.dumps(files))
        with launched(vm, False):
            vm.stream.settimeout(120)
            def run(command):
                rc, out, err = vm.call(b"x", command)
                if rc:
                    raise RuntimeError((command, rc, out, err))
                return (out+err).decode()
            yield run
    else:
        with Box("stress", cpus=8, memory=1024, kernel=label if label == "ubuntu" else None) as guest:
            def run(command):
                r = guest.checked("exec", cmd=command, limit=65536, timeout_ms=120000)
                return r["stdout"]+r["stderr"]
            yield run


def diagnose(label, intervals):
    samples = []
    with context(label) as run:
        facts = run("nproc && uname -r && stress-ng --version")
        if facts.splitlines()[0] != "8":
            raise RuntimeError(facts)
        for seconds in intervals:
            start = time.monotonic()
            output = run(CMD.format(seconds=seconds))
            elapsed = time.monotonic()-start
            memory = [int(line.split()[1]) for line in run(MEMORY).splitlines()]
            problems = [s for s in output.splitlines() if re.search(r" (warn|error|fail):", s)]
            frames = re.search(r"metrc:\s+\[\d+\]\s+sockpair\s+(\d+)", output)
            if not frames or "successful run completed" not in output:
                raise RuntimeError(output)
            samples.append(dict(requested=seconds, wall_seconds=elapsed, bogo_ops=int(frames[1]),
                                oom_kill=memory[0], available_kib=memory[1], messages=problems,
                                **({"log": output} if problems else {})))
            print(label, seconds, elapsed, problems, flush=True)
    return dict(label=label, guest=facts, samples=samples)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--serial", action="store_true", help="Run the three VMs one at a time")
    p.add_argument("--short", type=int, default=20)
    p.add_argument("--long", type=int, default=5)
    p.add_argument("--output", type=Path, default=ROOT/"bench/results/ipc-diagnostic.json")
    a = p.parse_args()
    BUILD.mkdir(parents=True, exist_ok=True)
    intervals = [3] * a.short + [30] * a.long
    with ThreadPoolExecutor(1 if a.serial else 3) as executor:
        labels = ["optimized", "ubuntu", "firecracker"]
        results = list(executor.map(lambda label: diagnose(label, intervals), labels))
    a.output.write_text(json.dumps(dict(command=CMD, cpus=8, memory_mib=1024, concurrent=not a.serial,
                            time=datetime.now(timezone.utc).isoformat(), firecracker=VERSION,
                            results=results), indent=2)+"\n")
