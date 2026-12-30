#!/usr/bin/env python3
"""Pair Linux VMM builds on scheduling, page permissions and process launch.

Boot a real Alpine guest, pin a thread to each vCPU, check every handoff
and optionally change page permissions after each barrier. Repeat after a
rewind. Use the same guest executable in all trials. Save raw counters.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time
from launch import version
from measure import Box, ROOT, Run, pss, require, timed
from pages import allocator
import bloodbox


def sample(path, kernel, cpus, loops, program, order):
    before = bloodbox.ROOT
    try:
        bloodbox.ROOT = path
        state = allocator()
        start = time.perf_counter_ns()
        with Box("alpine",kernel=kernel,memory=512 if kernel else 192,cpus=cpus) as vm:
            require(vm.info()["state"] == "ready", "guest failed to boot")
            ready = (time.perf_counter_ns()-start)/1000
            vm.put("handoff",program)
            vm.checked("exec",cmd="chmod 700 handoff")
            mark, _ = timed(vm.mark)
            results = {}
            for run in ("first","after"):
                require(vm.read("handoff",binary=True) == program, "executable differs")
                for protect in ([0,1] if order%2 == 0 else [1,0]):
                    name = ("protect_" if protect else "barrier_")+run
                    prior = vm.metrics()
                    elapsed, r = timed(vm.checked,"exec",cmd=f"./handoff {cpus} {loops} {protect}",
                                       timeout_ms=60000)
                    m = vm.metrics()
                    require(not r["stderr"],r)
                    fields = list(map(int,r["stdout"].split()))
                    require(len(fields)==4 and fields[:3]==[cpus,loops,protect],r)
                    results["features"] = fields[3]
                    results[name+"_us"] = elapsed
                    results[name+"_cpu_us"] = m["cpu_us"]-prior["cpu_us"]
                    if prior.get("vcpu") and m.get("vcpu"):
                        results[name] = {k:v-prior["vcpu"][k] for k,v in m["vcpu"].items()}
                def launch():
                    for j in range(12):
                        r = vm.checked("exec",cmd=f"echo {j}")
                        require(r["stdout"] == f"{j}\n" and not r["stderr"],r)
                results["exec_"+run+"_us"] = timed(launch)[0]/12
                if run=="first":
                    results["rewind_us"] = timed(vm.rewind)[0]
            return dict(ready_us=ready,mark_us=mark,pss_kib=pss(vm),host=state,**results)
    finally:
        bloodbox.ROOT = before


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds",type=int,default=6)
    p.add_argument("--loops",type=int,default=200)
    p.add_argument("--cpus",type=int,nargs="+",default=[2,4,8,16,32])
    p.add_argument("--kernels",nargs="+",choices=["fast","ubuntu"],default=["fast","ubuntu"])
    p.add_argument("--baseline")
    p.add_argument("--output",type=Path, default=ROOT/"bench/results/smp.json")
    args = p.parse_args()
    if not (1 <= args.rounds <= 256 and 1 <= args.loops <= 100000 and
            all(1 <= i <= 32 for i in args.cpus) and
            all(len(x) == len(set(x)) for x in (args.cpus,args.kernels))):
        p.error("use distinct CPU counts 1–32, 1–256 rounds and 1–100000 loops")
    versions = ["bloodbox"]
    if args.baseline:
        if args.baseline in (".","..","bloodbox") or Path(args.baseline).name != args.baseline:
            p.error("use the name of a trusted earlier binary under build/")
        versions.append(args.baseline)
    files = ["libbbchannel.so","alpine.sqfs","initrd","vmlinux","vmlinux-smp"]
    if "ubuntu" in args.kernels:
        files += ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"]
    run = Run(args.output, files+versions[1:]+["guest-smp","../bench/guest_smp.c","../bench/smp.py",
                                              "../bloodbox.py"],__doc__)
    program = (ROOT/"build/guest-smp").read_bytes()
    with ExitStack() as stack:
        paths = {v:stack.enter_context(version(v,files)) for v in versions}
        for kind in args.kernels:
            for count in args.cpus:
                data = {v:[] for v in versions}
                for n in range(args.rounds):
                    for order,v in enumerate(versions if n%2==0 else versions[::-1]):
                        row = sample(paths[v],None if kind=="fast" else kind,count,args.loops,program,n)
                        data[v].append(dict(row,round=n,order=order))
                for v,rows in data.items():
                    run.record("smp",rows,kernel=kind,cpus=count,loops=args.loops,binary=v)
    run.finish()


if __name__ == "__main__":
    main()
