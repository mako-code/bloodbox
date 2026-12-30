#!/usr/bin/env python3
"""Measure a busy guest's first scheduled wakeup after the controller goes idle.

Run two VMs, each with two runnable register-checking threads on every vCPU.
Alternate clock policies within each pair, rewind to the identical armed
point in the corresponding guest and wait on the host. Measure only the
request to sleep 1 ms in the guest through completion. Keep the intentional
host pause, reset time and subsequent register check separate.
"""
import argparse
from contextlib import ExitStack
import time
from measure import Box, ROOT, Run, timed, require
from cpu_state import response


def measure(report, kernel, cpus, rounds, gaps, longer):
    with ExitStack() as stack:
        guests = {}
        for mode in ("wall", "active"):
            vm = stack.enter_context(Box(kernel=kernel, memory=384 if kernel else 128, cpus=cpus, clock=mode))
            vm.put("probe", (ROOT / "build/guest-state").read_bytes())
            vm.checked("exec", cmd="chmod 700 probe")
            p = stack.enter_context(vm.popen(["./probe", str(cpus), "2"]))
            width = response(p, b"", 1, cpus, cpus*2)["vector_bits"]
            vm.mark()
            guests[mode] = (vm, p, width)

        for gap in [*gaps, *longer]:
            if gap in longer and "wall" in guests:
                # The longer trials are intentionally active-only. Finish
                # the paired wall guest at its last measured boundary.
                vm, p, bits = guests.pop("wall")
                vm.rewind()
                response(p, b"q", 1, cpus, cpus*2, bits)
                vm.close()
            modes = ("active",) if gap in longer else ("wall", "active")
            samples = {mode: [] for mode in modes}
            count = 2 if gap in longer else rounds
            for i in range(-1, count):
                for mode in (modes if i % 2 == 0 else reversed(modes)):
                    vm, p, bits = guests[mode]
                    before = vm.info()["suspended_us"]
                    reset, _ = timed(vm.rewind)
                    start = time.perf_counter_ns()
                    if gap:
                        time.sleep(gap / 1000)
                    stopped = (time.perf_counter_ns() - start) / 1000
                    duration, _ = timed(vm.advance, 1)
                    suspended = vm.info()["suspended_us"] - before
                    release, state = timed(response, p, b"n", 2, cpus, cpus*2, bits)
                    if mode == "wall":
                        require(not suspended, "wall policy excluded elapsed time")
                    elif gap:
                        require(suspended + 1000 >= stopped, (stopped, suspended))
                    if i >= 0:
                        samples[mode].append(dict(first_wakeup_us=duration, reset_us=reset, release_us=release,
                                                  host_idle_us=stopped, suspended_us=suspended, state=state))
            for mode in modes:
                report.record("busy wakeup", samples[mode], clock=mode, kernel=kernel or "fast", cpus=cpus,
                              threads=cpus*2, requested_idle_ms=gap, guest_sleep_ms=1)
        for vm, p, bits in guests.values():
            vm.rewind()
            response(p, b"q", 1, cpus, cpus*2, bits)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--gaps", type=int, nargs="+", default=[0, 50, 200])
    parser.add_argument("--longer", type=int, nargs="*", default=[2000])
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4], choices=range(1, 33))
    parser.add_argument("--output", default=ROOT / "bench/results/suspend.json")
    args = parser.parse_args()
    require(args.rounds >= 1 and all(0 <= g <= 200 for g in args.gaps), "paired gaps must be 0..200 ms")
    require(all(g > 200 for g in args.longer), "use longer only for active clock gaps over 200 ms")
    report = Run(args.output, ["guest-state","alpine.sqfs","vmlinux-smp",
                              "kernels/ubuntu/initrd","kernels/ubuntu/vmlinuz"], __doc__)
    for k in (None, "ubuntu"):
        for n in args.cpus:
            measure(report,k,n,args.rounds,args.gaps,args.longer)
    report.finish()
