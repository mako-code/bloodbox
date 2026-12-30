#!/usr/bin/env python3
"""Fresh agent VM boots on small and transparent huge pages.

Force 4 KiB pages to exercise the fragmented-host path without inducing
memory pressure. Also record the automatic or requested huge-page policy.
A request for huge pages does not guarantee their allocation. Every boot
uses the same Alpine userspace and verifies one command plus a readback.
"""
import argparse
from pathlib import Path
import time

from measure import Box, ROOT, Run, pss, require


def allocator():
    info = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, rest = line.split(":", 1)
            if key in ("MemAvailable", "MemFree", "AnonHugePages"):
                info[key] = int(rest.split()[0])
        zones = []
        for line in Path("/proc/buddyinfo").read_text().splitlines():
            if "Normal" in line:
                counts = line.split("Normal")[1].split()
                zones.append(sum(int(n) << (i-9) for i,n in enumerate(counts) if i >= 9))
        if zones:
            info["largest_zone_free_2mib_blocks"] = max(zones)
        for k in ("cpu", "memory"):
            info[k+"_pressure"] = float(Path("/proc/pressure", k).read_text().split()[1].split("=")[1])
    except OSError:
        pass
    return info


def sample(kernel, size, mode, cpus):
    conditions = allocator()
    start = time.perf_counter_ns()
    with Box("alpine",kernel=kernel,memory=size,page_policy=mode,cpus=cpus) as vm:
        info = vm.info()
        ready = time.perf_counter_ns()
        r = vm.checked("exec",cmd="printf ready > flag && printf done")
        require(r["stdout"] == "done" and not r["stderr"],r)
        first = time.perf_counter_ns()
        require(vm.read("flag") == "ready","incorrect readback")
        require(mode == "auto" or info["page_policy"] == mode,info)
        metrics = vm.metrics()
        status = Path(f"/proc/{vm.process.pid}/status").read_text()
        peak = int(next(l.split()[1] for l in status.splitlines() if l.startswith("VmHWM:")))
        row = dict(ready_us=(ready-start)/1000, first_us=(first-start)/1000, mode=info["page_policy"],
                   pss_kib=pss(vm), peak_rss_kib=peak, hint_us=info["hint_us"],
                   cpu_us=metrics["cpu_us"], host_before=conditions, vcpu=metrics.get("vcpu"))
        if row["vcpu"]:
            row["faults"] = row["vcpu"]["pf_fixed"]
        return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds",type=int,default=10)
    parser.add_argument("--cpus",type=int,default=1)
    parser.add_argument("--modes",nargs="+",choices=["auto","small","huge"],default=["small","auto"])
    parser.add_argument("--stock",action="store_true",help="also test Ubuntu's distribution kernel")
    parser.add_argument("--output",type=Path,default=ROOT/"bench/results/pages.json")
    args = parser.parse_args()
    require(args.rounds > 0 and 1 <= args.cpus <= 32, "invalid rounds or CPU count")
    require(len(args.modes)==len(set(args.modes)), "duplicate mode")
    profiles = [(None,64),(None,128)]
    assets = ["alpine.sqfs","../bloodbox.py","../bench/pages.py"]
    if args.cpus > 1:
        assets.append("vmlinux-smp")
    if args.stock:
        assets += ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"]
        profiles.extend([("ubuntu",256), ("ubuntu",384), ("ubuntu",1024)])
    report = Run(args.output, assets, __doc__)
    for kernel,size in profiles:
        rows = {m:[] for m in args.modes}
        for i in range(args.rounds + 1):
            order = args.modes[::1 if i%2 else -1]
            for mode in order:
                row = sample(kernel, size, mode, args.cpus)
                if i:
                    rows[mode].append(row)
        for mode, samples in rows.items():
            report.record("boot",samples,kernel=kernel or "fast",memory_mib=size,
                          mode=mode,cpus=args.cpus,image="alpine")
    report.finish()


if __name__ == "__main__":
    main()
