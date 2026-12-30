#!/usr/bin/env python3
"""Measure a large write followed by repeated small attempts on the same VM."""
import argparse
from contextlib import ExitStack
from statistics import median

from measure import Box, ROOT, Run, guest, pss, require, timed


def trial(policy, mode, size, edits):
    with ExitStack() as stack:
        source = stack.enter_context(Box("alpine", memory=max(128, size * 3), sparse_ram=policy))
        guest(source, "printf original >sentinel")
        vm = source if mode == "mark" else stack.enter_context(source.fork())
        if mode != "branch":
            vm.mark()
        info = vm.info()
        require(bool(info["sparse_mib"]) == policy, info)
        before = pss(vm)
        writes, out = timed(guest, vm, "dd if=/dev/zero of=bulk bs=1M count=" + str(size)
                             + " 2>/dev/null && stat -c %s bulk", timeout_ms=120000)
        require(int(out) == size << 20, "wrong file size")
        peak = pss(vm)
        reset, _ = timed(vm.rewind)
        after = pss(vm)
        verify = "test ! -e bulk && test ! -e edit && cat sentinel"
        resume, out = timed(guest, vm, verify)
        require(out == "original", "incomplete rewind")
        repeat, work = [], []
        for i in range(edits):
            vm.write("edit", str(i))
            require(vm.read("edit") == str(i), "edit failed")
            t, _ = timed(vm.rewind)
            repeat.append(t)
            t, out = timed(guest, vm, verify)
            require(out == "original", "corrupt second rewind")
            work.append(t)
        return dict(write_us=writes, reset_us=reset, resume_us=resume, before_kib=before,
                    peak_kib=peak, after_kib=after, repeated_us=median(repeat),
                    verify_us=median(work), repeated=repeat, checks=work, sparse_mib=info["sparse_mib"],
                    memory_mib=vm.memory, pages=info["page_policy"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", default=8, type=int)
    parser.add_argument("--edits", default=12, type=int)
    parser.add_argument("--mib", type=int, nargs="+", default=[32,128])
    parser.add_argument("--modes", nargs="+", choices=["mark","branch","branch-mark"],
                        default=["branch","mark","branch-mark"])
    parser.add_argument("--output", default=ROOT/"bench/results/rollback.json")
    args = parser.parse_args()
    require(args.rounds >= 1 and args.edits >= 1 and all(8 <= n <= 1024 for n in args.mib),
            "positive trial counts and writes of 8 to 1024 MiB")
    suite = Run(args.output, ["alpine.sqfs"], "Alternate KVM logging alone with anonymous sparse "
                "windows. Paired new VMs in reverse order on odd rounds. After one large tmpfs "
                "write and rewind, each small edit is written, read, undone and checked. "
                "Repeated values summarize per-VM medians. PSS covers only the active VM process.")
    for size in args.mib:
        for mode in args.modes:
            samples = {True: [], False: []}
            for i in range(args.rounds):
                for sparse in (i % 2 == 0, i % 2 != 0):
                    samples[sparse].append(trial(sparse, mode, size, args.edits))
            for option, values in samples.items():
                suite.record(mode, values, write_mib=size, sparse=option, edits_per_round=args.edits)
    suite.finish()


if __name__ == "__main__":
    main()
