#!/usr/bin/env python3
"""Checked Linux agent workflows. These are separate from the cross-product matrix.

For each trial compare APIs on one warm VM, rotating the order each round.
Every coding-loop step runs a new /bin/sh -c. File trials use 128-byte files.
Resident interpreter trials report initial startup separately and run the
fresh-process baseline before opening a resident interpreter on that guest.
Disposable cells inherit the warmed interpreter. The separate shell replay
uses the same five scripts, with no promise of fresh-shell semantics.
"""
import argparse
from pathlib import Path

from measure import Box, ROOT, Run, pss, require, timed
from workload import STEPS


def ordered(modes, i):
    offset = (i // 2) % len(modes)
    tasks = modes[offset:] + modes[:offset]
    return tasks[::-1] if i % 2 else tasks


def checked(result, expected):
    require(result["ok"] and not result["timed_out"] and not result["stderr"] and
            not result["stdout_truncated"] and not result["stderr_truncated"] and
            result["stdout"] == expected, result)


def coding(vm, rounds):
    commands = [s for s, _ in STEPS]
    requests = [dict(op="exec",cmd=s) for s in commands]
    variants = ["separate", "batch", "exec_many", "atomic"]

    def run(mode):
        if mode == "separate":
            return [vm.exec(s) for s in commands]
        if mode == "batch":
            return vm.batch(requests)
        reply = vm.exec_many(commands, atomic=mode == "atomic")
        require(reply["ok"] and not reply["rolled_back"], reply)
        return reply["results"]

    samples = []
    for i in range(rounds + 1):
        row = {}
        for mode in ordered(variants, i):
            elapsed, results = timed(run, mode)
            require(len(results) == len(STEPS), "incomplete plan")
            for result, (_, expected) in zip(results, STEPS):
                checked(result, expected)
            row[mode+"_us"] = elapsed
        if i:
            samples.append(row)
    return samples


def files(vm, count, rounds):
    paths = [f"file-{i}" for i in range(count)]
    queries = [dict(op="read", path=p) for p in paths]
    readers = ["separate", "batch", "read_many"]
    writers = ["separate", "batch", "apply", "atomic"]
    reads, writes = [], []

    def read(mode):
        if mode == "separate":
            return {p: vm.read(p) for p in paths}
        if mode == "read_many":
            return vm.read_many(paths)
        rows = vm.batch(queries)
        require(len(rows) == count and all(r["ok"] and not r["stdout_truncated"] for r in rows), rows)
        return {p: r["stdout"] for p, r in zip(paths, rows)}

    def write(mode, payload):
        if mode == "separate":
            for p, text in payload.items():
                vm.write(p, text)
        elif mode == "batch":
            rows = vm.batch([dict(op="write", path=p, data=text) for p,text in payload.items()])
            require(len(rows) == count and all(r["ok"] for r in rows), rows)
        else:
            result = vm.write_many(payload, atomic=mode == "atomic")
            require(result["patch"]["committed"] and result["patch"]["completed"] == count, result)

    for i in range(rounds + 1):
        data, sent = {}, {}
        for mode in ordered(writers, i):
            payload = {p: f"{mode}-{i}-{p}".ljust(128, ".") for p in paths}
            sent[mode+"_us"], _ = timed(write, mode, payload)
            require(vm.read_many(paths) == payload, f"incomplete {mode} write")
        for mode in ordered(readers, i):
            data[mode+"_us"], contents = timed(read, mode)
            require(contents == payload, f"incorrect {mode} read")
        if i:
            reads.append(data)
            writes.append(sent)
    return reads, writes


def interpreters(report, image, kernel, rounds, calls):
    language = {"python":"python","node":"javascript"}.get(image, "shell")
    memory = 512 if kernel else 128 if image != "node" else 192

    def program(i):
        if language == "python":
            source = f"print({i}+42)"
            return ["python","-c",source], source
        if language == "javascript":
            source = f"console.log({i}+42)"
            return ["node","-e",source], source
        source = f"echo $(({i}+42))"
        return source, source

    with Box(image, memory=memory, kernel=kernel) as vm:
        fresh, cells, forks = [], [], []
        language_fn = getattr(vm, language)
        for i in range(rounds + 1):
            command, _ = program(i)
            elapsed, r = timed(vm.exec, command)
            checked(r, f"{i+42}\n")
            if i:
                fresh.append(dict(call_us=elapsed))
        startup, r = timed(language_fn, program(0)[1])
        checked(r, "42\n")
        for i in range(1,calls + 1):
            _, source = program(i)
            elapsed, r = timed(language_fn, source)
            checked(r, f"{i+42}\n")
            require(r["running"], r)
            cells.append(dict(call_us=elapsed))
        memory_kib = pss(vm)
        if language != "javascript":
            for i in range(calls + 1):
                _, source = program(i)
                elapsed, r = timed(language_fn, source, forked=True)
                checked(r, f"{i+42}\n")
                require(r["running"], r)
                if i:
                    forks.append(dict(call_us=elapsed))
            after_kib = pss(vm)
        if language == "shell":
            loops = []
            for i in range(rounds + 1):
                sample = {}
                for mode in ordered(["new_shell", "subshell", "resident"], i):
                    def replay():
                        for cmd, expected in STEPS:
                            r = vm.exec(cmd) if mode == "new_shell" else vm.shell(cmd, forked=mode == "subshell")
                            checked(r, expected)
                    sample[mode+"_us"] = timed(replay)[0]
                if i:
                    loops.append(sample)
        vm.cell_close()
    options = dict(kernel=kernel or "fast", image=image, language=language, memory_mib=memory)
    report.record("fresh process", fresh, **options)
    report.record("resident", cells, **options, startup_us=startup, pss_kib=memory_kib)
    if forks:
        report.record("disposable", forks, **options, pss_kib=after_kib)
    if language == "shell":
        report.record("interpreter coding", loops, **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=40)
    parser.add_argument("--calls", type=int, default=500)
    parser.add_argument("--stock", action="store_true", help="also test Ubuntu's distribution kernel")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/session.json")
    args = parser.parse_args()
    require(min(args.rounds, args.calls) > 0, "positive counts required")
    assets = [i+".sqfs" for i in ("alpine","ubuntu","python","node")]
    if args.stock:
        assets.extend(["kernels/ubuntu/initrd", "kernels/ubuntu/vmlinuz"])
    report = Run(args.output, assets + ["../bloodbox.py","../sdk/channel.py","../bench/workload.py",
                                       "../bench/session.py"], __doc__)
    for kernel in ([None,"ubuntu"] if args.stock else [None]):
        for image in ("alpine","ubuntu"):
            with Box(image,kernel=kernel) as vm:
                checked(vm.exec("echo ready"), "ready\n")
                options = dict(image=image, kernel=kernel or "fast", transport=vm.transport,
                               memory_mib=vm.memory)
                report.record("coding", coding(vm, args.rounds), **options)
                for count in (1,4,16,128):
                    reads,writes = files(vm, count, args.rounds)
                    report.record("read", reads, count=count, **options)
                    report.record("write", writes, count=count, **options)
        for image in ("alpine","ubuntu","python","node"):
            interpreters(report, image, kernel, args.rounds, args.calls)
    report.finish()


if __name__ == "__main__":
    main()
