#!/usr/bin/env python3
"""Compare demand paging with Bloodbox prefetch on fresh, unprepared VMs.

The clock starts before controller launch and stops at the checked answer.
One untimed boot per workload and policy warms the host file cache. Each
sample starts a new Linux kernel and a new process. No snapshots or pools.
"""
import argparse
from pathlib import Path
import time

from measure import Box, ROOT, Run, pss, require, timed

TASKS = {
    "alpine": (64, "printf ready", "ready"),
    "ubuntu": (64, "printf ready", "ready"),
    "python": (256, "python -c 'print(sum(range(1001)))'", "500500\n"),
    "node": (256, "node -e 'console.log(Array.from({length:1001},(_,i)=>i).reduce((a,b)=>a+b))'", "500500\n"),
    "gcc": (256, """printf '%s\\n' '#include <stdio.h>' \
'int main(void){int s=0; for(int i=1;i<=1000;i++)s+=i; printf("%d\\n",s);}' >sum.c &&
gcc -Wall -Werror -O2 sum.c -o sum && ./sum""", "500500\n"),
}


def trial(image, prefetch):
    memory, command, expected = TASKS[image]
    start = time.perf_counter_ns()
    vm = Box(image, memory=memory, prefetch=prefetch)
    try:
        r = vm.checked("exec", cmd=command, timeout_ms=60000)
        require(r["stdout"] == expected and not r["stderr"] and
                not r["stdout_truncated"] and not r["stderr_truncated"], r)
        cold = (time.perf_counter_ns() - start) / 1000
        mem = pss(vm)
        info = vm.info()
        require(info["prefetch"] == prefetch, "KVM_PRE_FAULT_MEMORY is required for this comparison")
    finally:
        shutdown, _ = timed(vm.close)
    return dict(cold_us=cold, setup_us=info["setup_us"], command_us=r["elapsed_us"],
                close_us=shutdown, pss_kib=mem, page_policy=info["page_policy"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--images", nargs="+", choices=list(TASKS), default=list(TASKS))
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/prefetch.json")
    args = parser.parse_args()
    require(args.rounds > 0, "positive rounds required")
    report = Run(args.output, [i+".sqfs" for i in args.images], __doc__)
    for image in args.images:
        samples = {False: [], True: []}
        for enabled in samples:
            trial(image, enabled)
        for i in range(args.rounds):
            for enabled in [i % 2 == 0, i % 2 != 0]:
                samples[enabled].append(trial(image, enabled))
        for enabled, rows in samples.items():
            report.record(image, rows, prefetch=enabled, memory_mib=TASKS[image][0])
    report.finish()


if __name__ == "__main__":
    main()
