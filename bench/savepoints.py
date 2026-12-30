#!/usr/bin/env python3
"""Measure a stack of nested whole-VM savepoints around a live interpreter.

The Python guest allocates the measured heap *after* a public RAM mark.
Edit, rewrite and mixed runs use a heap filled with a repeating byte.
Field and scatter change a byte per page in a non-repeating allocation.
Unique writes different data to every page at each level. The host checks
a checksum of the complete heap after every undo and verifies the mark.
Include the guest edit in total time because write tracking can slow it
down. Timings exclude validation. Memory is the VMM process PSS,
including the interpreter and kernel, measured with the stack still live.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import random
import statistics
import zlib

from launch import version
from measure import Box, ROOT, Run, pss, require, timed
from pages import allocator
import bloodbox


def probe(vm, source):
    r = vm.python(source, timeout_ms=60000)
    require(r["ok"] and r["running"] and not r["stderr"], r)
    return r["stdout"].strip()

# Generate the heap in blocks to avoid allocating a second heap in the
# guest. Use a host-side byte model as the reference for each rollback.
FILL = """
import random
def fill(seed):
    source = random.Random(seed)
    for pos in range(0,len(buf),262144):
        memoryview(buf)[pos:pos+262144] = source.randbytes(262144)
"""

def fill(data, seed):
    r = random.Random(seed)
    for start in range(0,len(data),262144):
        data[start:start+262144] = r.randbytes(262144)


def sample(path, args, mib, mode):
    prior = bloodbox.ROOT
    bloodbox.ROOT = path
    size = mib << 20
    try:
        with Box("python-ready", cpus=args.cpus, memory=max(192, mib*2+128)) as vm:
            varied = mode in ("field","scatter","unique")
            probe(vm, "import zlib; depth = -1\n" + (FILL if varied else ""))
            root, _ = timed(vm.mark)
            data = bytearray(b"x")*size
            probe(vm, f"buf = bytearray(b'x') * {size}; depth = 0" + ("; fill(79)" if varied else ""))
            if varied:
                fill(data, 79)
            first = pss(vm)
            host = allocator()
            creates, undos, edits, keep, layers = [], [], [], [], []
            for i in range(args.levels):
                state = allocator() if args.allocator else None
                cost, ticket = timed(vm.create_savepoint)
                creates.append(cost)
                layers.append(dict(op="create", level=i+1, cost_us=cost))
                if state:
                    layers[-1]["allocator"] = state
                keep.append((ticket, zlib.crc32(data)))
                rewrite = mode in ("rewrite","unique") or (mode == "mixed" and i >= args.levels // 4)
                if mode == "unique":
                    fill(data, 80+i)
                    change = f"fill({80+i})"
                elif mode in ("field", "scatter"):
                    off = 123 if mode == "field" else (919*i+151)%4096
                    data[off::4096] = bytes([i+1]) * (size//4096)
                    change = f"buf[{off}::4096] = bytes([{i+1}]) * (len(buf)//4096)"
                elif rewrite:
                    data[:] = bytes([i+1]) * size
                    change = f"memoryview(buf)[:] = bytes([{i+1}]) * len(buf)"
                else:
                    pos = (size//args.levels)*i
                    data[pos] = i+1
                    change = f"buf[{pos}] = {i+1}"
                edit, _ = timed(probe, vm, f"depth += 1; {change}")
                edits.append(edit)
                layers[-1].update(edit_us=edit, rewrite=rewrite)
            peak = pss(vm)
            info = vm.info()
            require(info["savepoint_depth"] == args.levels, "incorrect depth")
            usage = {k:v for k,v in info.items() if k.startswith("savepoint_") and k.endswith("_bytes")}
            check = "print(depth, zlib.crc32(buf))"
            require(probe(vm, check) == f"{args.levels} {zlib.crc32(data)}", "leaf mismatch")
            for i in reversed(range(args.levels)):
                ticket, expected = keep[i]
                cost, r = timed(vm.rollback, ticket)
                require(r["ticket"] == ticket and r["savepoint_depth"] == i, r)
                require(probe(vm, check) == f"{i} {expected}", (i,expected))
                undos.append(cost)
                layers.append(dict(op="rollback", level=i+1, cost_us=cost, internal_us=r["rewind_us"]))
            require(not any(vm.info()[k] for k in usage), "live layers after rollback")
            after = pss(vm)
            vm.rewind()
            require(probe(vm, "print(depth, 'buf' in globals())") == "-1 False", "lost mark")
            vm.unmark()
            return dict(root_mark_us=root, before_kib=first, stacked_kib=peak, host_before=host,
                        create_max_us=max(creates), rollback_max_us=max(undos),
                        growth_kib=peak-first, after_kib=after, usage=usage, full_checks=args.levels+1,
                        create_us=statistics.median(creates), rollback_us=statistics.median(undos),
                        edit_us=statistics.median(edits), edit_total_us=sum(edits),
                        total_us=sum(creates)+sum(edits)+sum(undos),
                        create_total_us=sum(creates), rollback_total_us=sum(undos), levels=layers)
    finally:
        bloodbox.ROOT = prior


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", default=4, type=int)
    parser.add_argument("--levels", type=int, default=16)
    parser.add_argument("--mib", type=int, nargs="+", default=[1,64])
    parser.add_argument("--cpus", type=int, default=1)
    parser.add_argument("--modes", choices=("edit","rewrite","mixed","field","scatter","unique"),
                        nargs="+", default=["edit","rewrite","mixed","field","scatter","unique"])
    parser.add_argument("--baseline", help="trusted earlier VMM filename under build/")
    parser.add_argument("--allocator", action="store_true", help="sample host memory before each save")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/savepoints.json")
    args = parser.parse_args()
    if not (1 <= args.rounds <= 128 and 1 <= args.levels <= 16 and 1 <= args.cpus <= 32
            and all(1 <= i <= 256 for i in args.mib)
            and len(set(args.modes)) == len(args.modes) and len(set(args.mib)) == len(args.mib)):
        parser.error("use 1–128 rounds, 1–16 levels, 1–32 CPUs and distinct heap sizes in 1–256 MiB")
    files = ["libbbchannel.so","python-ready.sqfs","initrd","vmlinux"]
    if args.cpus > 1:
        files.append("vmlinux-smp")
    versions = ["bloodbox"]
    if args.baseline:
        if Path(args.baseline).name != args.baseline or args.baseline in ("bloodbox",".",".."):
            parser.error("choose a separate trusted build filename")
        versions.append(args.baseline)
    report = Run(args.output, files+versions[1:]+["../bench/savepoints.py","../bench/pages.py",
                                               "../bloodbox.py"], __doc__)
    with ExitStack() as stack:
        paths = {v:stack.enter_context(version(v, files)) for v in versions}
        for size in args.mib:
            for mode in args.modes:
                samples = {v:[] for v in versions}
                for n in range(args.rounds):
                    for i, v in enumerate(versions if n%2 == 0 else versions[::-1]):
                        row = sample(paths[v], args, size, mode)
                        samples[v].append(dict(row, round=n, order=i))
                for v, rows in samples.items():
                    report.record("savepoints", rows, binary=v, cpus=args.cpus, levels=args.levels,
                                  heap_mib=size, workload=mode)
    report.finish()


if __name__ == "__main__":
    main()
