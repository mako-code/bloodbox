"""Checked speculative workloads, including preparation, queueing and teardown.

All modes use identical sealed seeds containing a working language interpreter
or a shell-ready Linux VM. Each task modifies a file or variable and verifies
that it started from the original state. A branch and a pool lease each launch
a new VMM per task. Rollouts rewind an existing VM before returning the answer
and are for one trust domain only. Keep both latency and end-to-end throughput
when comparing these modes. Prepared capacity is finite.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import resource
import time

from measure import Box, ROOT, Run, require, timed

TASKS = {
    "exec": ("alpine", 64, "printf 0",
             "test ! -e result && : >result && printf %s {}"),
    "shell": ("ubuntu", 64, "n=0; echo $n", "n=$((n+{})); echo $n"),
    "python": ("python", 128, "n=0; print(n)", "n+={}; print(n)"),
    "javascript": ("node", 192, "globalThis.n=0; console.log(n)", "n+={}; console.log(n)"),
}


def verify(reply, n):
    require(reply["ok"] and not reply["stderr"] and reply["stdout"].strip() == str(n)
            and not reply["timed_out"] and not reply["stdout_truncated"], reply)


def cpu():
    me = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return sum(v.ru_utime+v.ru_stime for v in (me, children))*1e6


def exercise(seed, size, mode, language, jobs):
    template = TASKS[language][-1]

    def probe(vm):
        verify(getattr(vm, language)(template.format(137)), 137)

    elapsed = time.perf_counter_ns()
    started = cpu()
    with ExitStack() as stack:
        if mode in ("pool", "probed"):
            pool = stack.enter_context(seed.pool(size, warmup=None,
                                                probe=probe if mode == "probed" else None))
            require(pool.available == size, "pool underfilled")
        elif mode == "rollouts":
            pool = stack.enter_context(seed.rollouts(size, language=language, warmup=template.format(137)))
        prepare = (time.perf_counter_ns()-elapsed)/1000

        def job(i):
            command = template.format(i)
            start = time.perf_counter_ns()
            if mode == "rollouts":
                reply = pool.run(command)
                verify(reply, i)
                return dict(answer_us=(time.perf_counter_ns()-start)/1000, rewind_us=reply["rewind_us"])
            with seed.branch() if mode == "branch" else pool.acquire(timeout=60) as vm:
                checked_out = time.perf_counter_ns()
                pid = vm.process.pid
                verify(getattr(vm, language)(command), i)
                answer = time.perf_counter_ns()
            require(vm.process.returncode is not None, "leased VM survived")
            return dict(pid=pid, checkout_us=(checked_out-start)/1000, tool_us=(answer-checked_out)/1000,
                        answer_us=(answer-start)/1000, release_us=(time.perf_counter_ns()-answer)/1000)

        dispatch = time.perf_counter_ns()
        with ThreadPoolExecutor(max_workers=size) as workers:
            rows = list(workers.map(job, range(1, jobs+1)))
        busy = (time.perf_counter_ns()-dispatch)/1000
    total = (time.perf_counter_ns()-elapsed)/1000
    cost = cpu()-started
    if mode != "rollouts":
        require(len({r["pid"] for r in rows}) == jobs, "an old VM was leased twice")
    return rows, dict(prepare_us=prepare, pool_and_jobs_us=total, clients_us=busy, cpu_us=cost,
                      cpu_per_job_us=cost/jobs, total_per_job_us=total/jobs,
                      inclusive_per_s=jobs*1e6/total, clients_per_s=jobs*1e6/busy)


def workload(run, language, size, args):
    image, mem, initial, template = TASKS[language]
    start = time.perf_counter_ns()
    with Box(image, memory=mem) as vm:
        verify(getattr(vm, language)(initial), 0)
        template_us, seed = timed(vm.template, warmup_op=language, warmup=template.format(137))
    with seed:
        provision = (time.perf_counter_ns()-start)/1000
        modes = ["branch", "pool", "probed", "rollouts"]
        samples = {k: [] for k in modes}
        blocks = {k: [] for k in modes}
        for index in range(args.blocks):
            for mode in modes:
                jobs = args.trials if mode == "rollouts" else args.jobs
                rows, block = exercise(seed, size, mode, language, jobs)
                blocks[mode].append(block)
                samples[mode].extend(rows)
            modes = modes[1:] + modes[:1]
        for mode, rows in samples.items():
            shared = dict(language=language, clients=size, memory_mib=mem, mode=mode,
                          prepare_seed_us=provision, captured_template_us=template_us)
            run.record(image, rows, workload="answers", **shared)
            run.record(image, blocks[mode], workload="inclusive", **shared)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, nargs="+", default=[1,4])
    parser.add_argument("--jobs", type=int, default=24)
    parser.add_argument("--trials", type=int, default=1000)
    parser.add_argument("--blocks", type=int, default=4)
    parser.add_argument("--languages", nargs="+", choices=list(TASKS), default=list(TASKS))
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/pools.json")
    args = parser.parse_args()
    require(all(0 < n <= 256 for n in args.size) and args.blocks > 0 and
            min(args.jobs, args.trials) >= max(args.size), "give each client at least one job")
    run = Run(args.output, [TASKS[k][0]+".sqfs" for k in args.languages], __doc__)
    for language in args.languages:
        for size in args.size:
            workload(run, language, size, args)
    run.finish()


if __name__ == "__main__":
    main()
