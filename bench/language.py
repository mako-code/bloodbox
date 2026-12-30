#!/usr/bin/env python3
"""Real language servers, inherited project state and independent branch diagnostics.

Cold elapsed time includes the controller, guest boot, project installation
(including upload of the pinned gopls binary), server initialization and a
checked hover. Branch elapsed time starts before creating a new controller.
In-place trials include reverting the whole guest, including its open buffers.
The standard exit notification and real server exit status are reported
separately. Microsoft TypeScript issue 64742 can cause a nonzero exit.
"""
import argparse
from contextlib import ExitStack
import time
from measure import Box, Run, ROOT, require, timed, pss
from project import GO, TYPESCRIPT


def first(project, vm, key):
    server = vm.attach_lsp(key)
    value = project.hover(server)
    project.diagnose(server)
    return value


def fresh(project, suite, kernel, cpus, n, rounds, queries):
    results = []
    for _ in range(n):
        begin = time.perf_counter_ns()
        with Box(project.image, cpus=cpus, memory=512, kernel=kernel) as vm:
            vm.checked("info")
            boot = (time.perf_counter_ns()-begin)/1000
            install, _ = timed(project.install, vm)
            startup, server = timed(project.start, vm)
            with server:
                opened, _ = timed(server.open_document, project.file, project.language)
                hover, _ = timed(project.hover, server)
                total = (time.perf_counter_ns()-begin)/1000
                project.diagnose(server)
                project.check_navigation(server)
                result = dict(boot_us=boot, install_us=install, initialize_us=startup, open_us=opened,
                              first_hover_us=hover, cold_to_hover_us=total, pss_kib=pss(vm))
                results.append(result)
                if len(results) == n:
                    profile(project, suite, kernel, cpus, vm, server, rounds, queries)
                project.diagnose(server)
                result["shutdown_us"], end = timed(server.shutdown)
                result.update(server_exit=end.code, exit_clean=end.code == 0,
                              stdout_tail=end.stdout[-1024:].decode("utf-8","replace"),
                              stderr_tail=end.stderr[-1024:].decode("utf-8","replace"))
                require(end.done, end)
                if end.code != 0:
                    require(project is TYPESCRIPT and end.code == 1 and
                            (b"handling method 'exit': EOF" in end.stdout or b"context canceled" in end.stderr), end)
            require(not vm.processes(), "server slot was not released")
            require(vm.checked("exec", cmd="grep ^oom_kill /proc/vmstat")["stdout"] == "oom_kill 0\n", "guest OOM")
    suite.record("cold language server", results, server=project.language, kernel=kernel or "fast", cpus=cpus,
                 shutdown_successes=sum(r["exit_clean"] for r in results))


def profile(project, suite, kernel, cpus, vm, server, rounds, queries):
    opts = dict(server=project.language, kernel=kernel or "fast", cpus=cpus)
    here = (project.file, project.line, project.char)
    rows = []
    for i in range(queries):
        row = {}
        row["hover_us"], _ = timed(project.hover, server)
        row["definition_us"], location = timed(server.definition, *here)
        require(location and location[0]["uri"].endswith("/"+project.source), location)
        row["diagnostics_us"], _ = timed(project.diagnose, server)
        rows.append(row)
    suite.record("warm queries", rows, **opts)
    with ExitStack() as stack:
        capture, seed = timed(vm.template)
        stack.enter_context(seed)
        def exercise(branch):
            first(project, branch, server.id)
            project.change(branch.attach_lsp(server.id))
        training, trained = timed(seed.trained, exercise)
        stack.enter_context(trained)
        plain, hot = [], []
        for i in range(rounds):
            order = [(seed, plain), (trained, hot)]
            for source, samples in reversed(order) if i % 2 else order:
                row = {}
                start = time.perf_counter_ns()
                row["branch_us"], branch = timed(source.branch)
                with branch:
                    s = branch.attach_lsp(server.id)
                    row["hover_us"], _ = timed(project.hover, s)
                    row["ready_us"] = (time.perf_counter_ns()-start)/1000
                    row["diagnostics_us"], _ = timed(project.diagnose, s)
                    row["change_and_check_us"], _ = timed(project.change, s)
                    row["total_us"] = (time.perf_counter_ns()-start)/1000
                    row["pss_kib"] = pss(branch)
                    row["hint_pages"] = branch.info()["hint_pages"]
                    branch.rewind()
                    project.diagnose(s)
                    samples.append(row)
        for label, samples in (("plain", plain),("trained", hot)):
            suite.record("live language server fork", samples, **opts, method=label,
                         template_us=capture, training_us=training if label == "trained" else 0)
    mark, _ = timed(vm.mark)
    rows = []
    for i in range(queries):
        start = time.perf_counter_ns()
        edit, _ = timed(project.change, server)
        rewind, _ = timed(vm.rewind)
        restored, _ = timed(project.diagnose, server)
        rows.append(dict(change_and_check_us=edit, rewind_us=rewind, validate_us=restored,
                         overall_us=(time.perf_counter_ns()-start)/1000))
    vm.unmark()
    suite.record("live language server undo", rows, **opts, mark_us=mark)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--cold", type=int, default=4)
    parser.add_argument("--queries", type=int, default=100)
    parser.add_argument("--cpus", type=int, default=2, choices=range(1, 33))
    parser.add_argument("--stock", action="store_true")
    parser.add_argument("--output", default=ROOT/"bench/results/language.json")
    args = parser.parse_args()
    require(min(args.rounds, args.queries, args.cold) >= 1, "positive counts required")
    files = ["typescript.sqfs","golang.sqfs","guest-gopls","vmlinux-smp"]
    if args.stock:
        files += ["kernels/ubuntu/initrd","kernels/ubuntu/vmlinuz"]
    suite = Run(args.output, files, __doc__)
    for kernel in [None, "ubuntu"] if args.stock else [None]:
        for project in (TYPESCRIPT, GO):
            fresh(project, suite, kernel, args.cpus, args.cold, args.rounds, args.queries)
    suite.finish()


if __name__ == "__main__":
    main()
