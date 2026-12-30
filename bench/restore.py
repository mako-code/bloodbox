#!/usr/bin/env python3
"""Measure automatic page observation separately from warmup-based training.

A pair uses two fresh boots in alternating order. Cold time includes launch and
output. Save measures a durable checkpoint. Every branch starts a new controller
after the source has closed. The ready interval ends at checked stdout. PSS and
private memory cover only the VM process after that first tool.
"""
import argparse
from pathlib import Path
import time
import uuid

from measure import Box, ROOT, Run, guest, require, timed
from bloodbox import Profile, Snapshot

IMAGES = {"alpine": 64, "ubuntu": 64, "python": 128, "node": 192}


def call(vm, image, n):
    if image == "python":
        r = vm.python(f"print({n} + value)")
    elif image == "node":
        r = vm.javascript(f"console.log({n} + value)")
    else:
        r = vm.exec(f"printf '%s' $(({n} + 42))")
    require(r["ok"] and not r["stderr"] and r["stdout"].strip() == str(n+42), r)


def cold(vm, image):
    if image == "python":
        r = vm.python("value = 42; print(value)")
    elif image == "node":
        r = vm.javascript("globalThis.value = 42; console.log(value)")
    else:
        r = vm.exec("printf 42")
    require(r["ok"] and not r["stderr"] and r["stdout"].strip()=="42", r)


def memory(vm):
    text = Path(f"/proc/{vm.process.pid}/smaps_rollup").read_text()
    fields = {line.split(":")[0]: int(line.split()[1]) for line in text.splitlines()[1:] if ":" in line}
    return dict(pss_kib=fields["Pss"], private_kib=fields["Private_Clean"] + fields["Private_Dirty"],
                anonymous_kib=fields["Anonymous"])


def trial(image, observe, n):
    mem = IMAGES[image]
    require(not (ROOT/"state"/Profile(image,mem).filename).exists(),
            "a local tuning profile would override the observation experiment")
    snap = Snapshot(image, "obs-"+uuid.uuid4().hex, mem)
    try:
        begin = time.perf_counter_ns()
        with Box(image, memory=mem, observe=observe) as source:
            cold(source, image)
            launched = (time.perf_counter_ns()-begin)/1000
            guest(source, "printf persisted >file")
            check = guest(source, "cat /proc/sys/kernel/random/boot_id; cat file")
            require(len(check)==46 and check.endswith("\npersisted"), check)
            call(source, image, n)
            saved, _ = timed(source.snapshot, snap.name)
        allocated = snap.describe()["allocated_bytes"]
        begin = time.perf_counter_ns()
        with Box(image, memory=mem, observe=observe, snapshot=snap.name) as vm:
            call(vm,image,n+1)
            ready = (time.perf_counter_ns()-begin)/1000
            info = vm.info()
            require(info["prefetch"] and not info["hint_pages"] and
                    bool(info["observed_pages"])==observe, info)
            meminfo = memory(vm)
            require(guest(vm, "cat /proc/sys/kernel/random/boot_id; cat file")==check, "bad restore")
            vm.write("file","updated")
            rewind,_ = timed(vm.rewind)
            after,_ = timed(call,vm,image,n+2)
            require(vm.read("file")=="persisted", "bad rewind")
        return dict(cold_us=launched, snapshot_us=saved, restore_us=ready, rewind_us=rewind,
                    setup_us=info["setup_us"], hint_us=info["hint_us"], after_rewind_us=after,
                    lifecycle_us=launched+saved+ready, allocated_kib=allocated//1024,
                    observed_pages=info["observed_pages"], **meminfo)
    finally:
        if snap in Snapshot.list(image):
            snap.delete()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--images", nargs="+", choices=list(IMAGES), default=list(IMAGES))
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/restore.json")
    args = parser.parse_args()
    require(args.rounds>0, "positive pair count required")
    report = Run(args.output, [i+".sqfs" for i in args.images], __doc__)
    for image in args.images:
        samples = {False: [], True: []}
        for i in range(args.rounds):
            for observe in (i%2==1,i%2==0):
                samples[observe].append(trial(image,observe,i))
        for mode,rows in samples.items():
            report.record(image,rows,observe=mode,memory_mib=IMAGES[image])
    report.finish()


if __name__ == "__main__":
    main()
