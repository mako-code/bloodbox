#!/usr/bin/env python3
"""Check live registers, TLS and guest clocks across concurrent x86 VM checkpoints.

Workers on every vCPU keep distinct x87, SIMD, control-word and GPR values in
registers while the controller captures the VM. They compare the data only after
the gate opens. Repeat each armed point on the source, after a rewind, after a
sealed fork and after a named disk restore. Use the highest available vector
width, selected in the guest by CPUID and XGETBV. This is a correctness stress
test. Latencies include deliberate guest scheduling and CPU load.
"""
import argparse
import time
import uuid
if __package__:
    from .measure import Box, ROOT, Run, timed, require
else:
    from measure import Box, ROOT, Run, timed, require


def response(p, cmd, epoch, cpus, n, bits=None):
    if cmd == b"q":
        r = p.communicate(cmd, timeout_ms=30000, max_bytes=2048)
        require(r.done and r.code == 0 and not r.stderr and r.accepted == 1, r)
        line = r.stdout
    else:
        end = time.monotonic() + 30
        line = b""
        while not line.endswith(b"\n"):
            part = p.io(cmd, wait_ms=250, limit=2048)
            require(not part.stderr and part.running and part.accepted == len(cmd),part)
            cmd = b""
            line += part.stdout
            require(len(line) <= 2048 and time.monotonic() < end, "worker stalled")
    parts = line.decode("ascii").split()
    require(len(parts) == 7 and parts[0] == ("verified" if cmd == b"q" else "armed"), line)
    count, online, workers, width, ns, ticks = map(int, parts[1:])
    require((epoch,cpus,n)==(count,online,workers) and width in (128,256,512),line)
    require(bits is None or bits == width,line)
    if cmd == b"q" or epoch > 1:
        require(ns > 0 and ticks > 0,line)
    return dict(vector_bits=width, min_ns=ns, min_ticks=ticks)


def verify(kernel, cpus, per_core, rounds, checks, seedable=False):
    n = cpus*per_core
    rows = []
    memory = (768 if kernel else 256) if cpus > 8 else (384 if kernel else 128)
    with Box("alpine",cpus=cpus,kernel=kernel,memory=memory,seedable=seedable) as vm:
        vm.put("state", (ROOT/"build/guest-state").read_bytes())
        vm.checked("exec",cmd="chmod 700 state")
        with vm.popen(["./state", str(cpus), str(per_core)]) as p:
            bits = response(p,b"",1,cpus,n)["vector_bits"]
            for i in range(rounds):
                vm.advance(1 + i % 9)
                # Change the register signatures in the source each round,
                # instead of repeatedly testing the exact same CPU image.
                name = "state-" + uuid.uuid4().hex
                save, result = timed(vm.snapshot, name)
                try:
                    sealing = seedable and i == 0
                    capture, seed = timed(vm.seal_template if sealing else vm.template)
                    with seed:
                        mark, _ = timed(vm.mark)
                        live = []
                        resets = []
                        for _ in range(checks):
                            live.append(response(p,b"n",i+2,cpus,n,bits))
                            resets.append(timed(vm.rewind)[0])
                            vm.advance(1)
                        vm.unmark()
                        child_time, child = timed(seed.branch)
                        with child, child.attach_process(p.id) as other:
                            forked = response(other,b"q",i+1,cpus,n,bits)
                        restored_time, restored = timed(Box, "alpine", cpus=cpus, memory=memory,
                                                        kernel=kernel,snapshot=name)
                        with restored, restored.attach_process(p.id) as other:
                            disk = response(other,b"q",i+1,cpus,n,bits)
                        parent = response(p,b"n",i+2,cpus,n,bits)
                        rows.append(dict(epoch=i+1, vector_bits=bits, workers=n, worker_checks=n*(checks+3),
                                         save_us=save, method=result["snapshot_method"], template_us=capture,
                                         sealed=sealing,
                                         mark_us=mark, rewind_samples=resets, fork_us=child_time,
                                         restore_us=restored_time, parent=parent, live=live, fork=forked,
                                         restored=disk))
                finally:
                    vm.delete(name)
            rows[-1]["final"] = response(p,b"q",rounds+1,cpus,n,bits)
            rows[-1]["worker_checks"] += n
        require(not vm.processes(),"unreleased guest process slot")
        require(vm.checked("exec",cmd="grep '^oom_kill ' /proc/vmstat")["stdout"]=="oom_kill 0\n",
                "guest OOM")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds",type=int,default=5)
    parser.add_argument("--seedable", action="store_true",
                        help="seal the first live epoch in place before continuing the remaining epochs")
    parser.add_argument("--checks",type=int,default=4)
    parser.add_argument("--workers",type=int,nargs="+",default=[1,2],choices=[1,2])
    parser.add_argument("--cpus",type=int,nargs="+",default=[1,2,4,8],choices=range(1,33))
    parser.add_argument("--kernels",nargs="+",default=["fast","ubuntu"],choices=["fast","ubuntu"])
    parser.add_argument("--output",default=ROOT/"bench/results/cpu-state.json")
    args = parser.parse_args()
    require(args.rounds > 0 and args.checks > 0, "rounds and checks must be positive")
    binaries = ["alpine.sqfs","guest-state","vmlinux-smp","../bench/cpu_state.py","../bloodbox.py"]
    if "ubuntu" in args.kernels:
        binaries += ["kernels/ubuntu/initrd","kernels/ubuntu/vmlinuz"]
    report = Run(args.output,binaries,__doc__)
    for kernel in args.kernels:
        for count in args.cpus:
            for n in args.workers:
                rows = verify(None if kernel=="fast" else kernel,count,n,args.rounds,args.checks,args.seedable)
                report.record("live CPU state",rows,cpus=count,kernel=kernel,workers_per_core=n,
                              vector_bits=rows[0]["vector_bits"], seedable=args.seedable,
                              verified_workers=sum(r["worker_checks"] for r in rows))
    report.finish()


if __name__ == "__main__":
    main()
