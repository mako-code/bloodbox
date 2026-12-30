#!/usr/bin/env python3
"""Time a four-call repair that depends on the first guest result.

Each checkout starts from the same resident interpreter and an incorrect
file. Read it, run the broken calculation, select an edit from its output,
write the fix and run it again. The attempt counter and file must be reset
on the next checkout. Include prepared capacity, reset and shutdown costs.
The host only selects a known literal. Guest-supplied code stays in the VM.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import time

from measure import Box, ROOT, Run, pss, require, stats, timed


WORK = {
    "alpine": ("shell", "n=0"),
    "ubuntu": ("shell", "n=0"),
    "python-ready": ("python", "n=0"),
    "node": ("javascript", "globalThis.n=0"),
}
MODES = ("branch", "trained", "pool", "sessions")
clock = time.perf_counter_ns


def calculate(vm, language, value):
    source = {
        "shell": 'n=$((n+1)); read -r factor <rule; printf "%s %s\\n" "$n" "$((factor*' + str(value) + '))"',
        "python": f"n+=1; print(n, int(open('rule').read())*{value})",
        "javascript": f"console.log(++n, Number(require('fs').readFileSync('rule','utf8'))*{value})",
    }
    reply = vm.checked(language, source=source[language])
    require(reply["running"] and not reply["stderr"] and not reply["stdout_truncated"], reply)
    return tuple(map(int, reply["stdout"].split()))


def repair(vm, language, case):
    value = 5 + case % 191
    require(vm.read("rule") == "2\n", "a previous change survived checkout")
    attempt, result = calculate(vm, language, value)
    require((attempt, result) == (1, 2 * value), ("unexpected interpreter state", attempt, result))
    expected = (3 + case % 2) * value
    adjustment = (expected - result) // value
    require(adjustment in (1, 2), "unexpected repair")
    vm.write("rule", "3\n" if adjustment == 1 else "4\n")
    require(calculate(vm, language, value) == (2, expected), "edit failed")


def measure(seed, language, mode, size, count):
    begin = clock()
    live = []
    with ExitStack() as context:
        def probe(vm):
            repair(vm, language, 237)

        if mode == "trained":
            seed = context.enter_context(seed.trained(probe))
        elif mode == "pool":
            pool = context.enter_context(seed.pool(size, warmup=None, probe=probe))
        elif mode == "sessions":
            pool = context.enter_context(seed.sessions(size, probe=probe))
        if mode in ("pool", "sessions"):
            require(pool.available == size, "pool underfilled")
        executor = context.enter_context(ThreadPoolExecutor(max_workers=size))
        prepared = clock()

        def use(i):
            start = clock()
            with seed.branch() if mode in ("branch", "trained") else pool.acquire(timeout=180) as vm:
                taken = clock()
                repair(vm, language, i)
                answer = clock()
                pid = vm.process.pid
                live.append(vm.process)
                memory = pss(vm)
                measured = clock()
            end = clock()
            require(vm.closed, "a checkout remained usable after release")
            return dict(pid=pid, checkout_us=(taken-start)/1000, work_us=(answer-taken)/1000,
                        answer_us=(answer-start)/1000, release_us=(end-measured)/1000,
                        total_us=(answer-start+end-measured)/1000, controller_pss_kib=memory)

        samples = list(executor.map(use, range(count)))
        dispatched = clock()
        processes = len({row["pid"] for row in samples})
        if mode == "sessions":
            require(processes <= size and pool.available == size, "missing or replaced worker")
        else:
            require(processes == count, "single-use worker was reused")
    end = clock()
    require(all(p.poll() is not None for p in live), "controller survived pool shutdown")
    return dict(prep_us=(prepared-begin)/1000, shutdown_us=(end-dispatched)/1000,
                elapsed_us=(end-begin)/1000, inclusive_per_s=count*1e9/(end-begin),
                dispatch_per_s=count*1e9/(dispatched-prepared),
                **{k: stats([row[k] for row in samples])["median"]
                   for k in ("checkout_us","work_us","answer_us","release_us","total_us","controller_pss_kib")},
                p95_us=stats([row["total_us"] for row in samples])["p95"],
                processes=processes, checkouts=samples)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=WORK, default=list(WORK))
    parser.add_argument("--sizes", type=int, nargs="+", default=[1,4])
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--tasks", type=int, default=16)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/sessions.json")
    args = parser.parse_args()
    if not (1 <= args.rounds <= 256 and 1 <= args.tasks <= 4096 and
            all(1 <= i <= min(args.tasks,64) for i in args.sizes) and
            all(len(x) == len(set(x)) for x in (args.images, args.modes, args.sizes))):
        parser.error("use distinct values, 1–256 rounds, 1–4096 tasks and 1–64 workers up to task count")
    files = ["../bench/sessions.py","../bloodbox.py","../sdk/pools.py","../sdk/sessions.py"]
    run = Run(args.output, files + [name+".sqfs" for name in args.images], __doc__)
    for image in args.images:
        language, initialization = WORK[image]
        with ExitStack() as stack:
            with Box(image, memory=192) as source:
                source.write("rule","2\n")
                source.checked(language, source=initialization)
                prepare, seed = timed(source.template)
                stack.enter_context(seed)
            for size in args.sizes:
                data = {mode:[] for mode in args.modes}
                for n in range(args.rounds):
                    offset = n % len(args.modes)
                    for order,mode in enumerate(args.modes[offset:]+args.modes[:offset]):
                        row = measure(seed,language,mode,size,args.tasks)
                        data[mode].append(dict(row, round=n, order=order))
                for mode, samples in data.items():
                    run.record("interactive", samples, image=image, workers=size, tasks=args.tasks,
                               mode=mode, template_us=prepare, memory_mib=192)
    run.finish()


if __name__ == "__main__":
    main()
