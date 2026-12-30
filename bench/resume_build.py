#!/usr/bin/env python3
"""Time a KVM branch through 80 more bytes of a live Linux build.

Each paired timing starts with the same unlinked file template and includes
opening the VM, optional memory preparation and reading a live build pipe.
The source build runs to completion first. Time each branch to the byte
target, then require evidence of a compile, assembly, archive or link step.
Use selfhost.py for identical binaries and guest boots. Cache conditioning affects
only the test's own template. Eviction is advisory. Record actual resident
data before each start, along with VMM reads, faults, CPU and memory.
The private mode skips nonresident data. Use private-all to explicitly
include cold storage reads. That can be much slower on large images.
"""
import argparse
from contextlib import ExitStack
import ctypes
import hashlib
import mmap
import os
from pathlib import Path
import time

from measure import Box, ROOT, Run, pss, require, timed
from selfhost import ENV, FILES, LOCK, collect, prepare, sources
from sdk.storage import _raw_extents


def condition(seed, cache):
    # File templates are immutable and unlinked. Open no user paths, and
    # never drop caches globally. All file reads are outside the timer.
    fd = seed._file.fileno()
    size = os.fstat(fd).st_size
    os.fsync(fd)
    spans = list(_raw_extents(fd, size))
    if cache == "evict":
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    else:
        buf = memoryview(bytearray(4 << 20))
        for start, end in spans:
            while start < end:
                n = os.preadv(fd, [buf[:end-start]], start)
                require(n > 0, "short read warming a template")
                start += n
    page = mmap.PAGESIZE
    bits = bytearray((size+page-1)//page)
    libc = ctypes.CDLL(None, use_errno=True)
    with mmap.mmap(fd, size, access=mmap.ACCESS_COPY) as mapping:
        start = ctypes.addressof(ctypes.c_char.from_buffer(mapping))
        vec = ctypes.byref(ctypes.c_char.from_buffer(bits))
        if libc.mincore(ctypes.c_void_p(start), ctypes.c_size_t(size), vec):
            raise OSError(ctypes.get_errno(), "mincore template")
    # mincore guarantees only the low bit of each byte.
    flags = bits.translate(bytes(i & 1 for i in range(256)))
    resident = sum(flags.count(1, a//page, (b+page-1)//page) for a,b in spans)
    allocated = sum((b+page-1)//page - a//page for a,b in spans)
    return dict(resident_kib=resident * (page//1024), backed_kib=allocated * (page//1024))


def capture(args, pinned, stack, run):
    pending = list(args.points)
    checkpoints = []
    with Box("gcc", memory=args.memory, cpus=args.cpus) as vm:
        info = prepare(vm, pinned)
        require(vm.info()["prefetch"], "requires KVM_PRE_FAULT_MEMORY")
        require(info["cpus"] == args.cpus, info)
        with vm.popen(["bash", "scripts/kernel.sh"], env=dict(ENV, JOBS=str(args.jobs))) as proc:
            log, err = bytearray(), bytearray()
            started = time.monotonic()
            while True:
                require(time.monotonic()-started < 2400, "builder time limit")
                part = proc.io(wait_ms=2000, shutdown=True, limit=262144)
                log.extend(part.stdout)
                err.extend(part.stderr)
                require(len(log)+len(err) <= 16 << 20, "excessive build output")
                count = log.count(b"  CC      ")
                if part.done:
                    break
                if pending and count >= pending[0] and part.running:
                    point = pending.pop(0)
                    dt, seed = timed(vm.template, storage="file")
                    stack.enter_context(seed)
                    checkpoints.append((point, count, seed, proc.id))
                    print(f"Captured after {count} C compiler lines in {dt/1e6:.3f}s", flush=True)
            require(not pending and part.code == 0 and b"OBJCOPY vmlinux" in log,
                    (pending, part.code, err[-800:]))
        collect(vm, info)
        info.update(compiler_lines=count, stderr_bytes=len(err), stdout_bytes=len(log))
        run.record("source", [info], cpus=args.cpus, jobs=args.jobs, memory_mib=args.memory)
    return checkpoints


def sample(args, seed, process, mode, cache):
    row = condition(seed, cache)
    start = time.perf_counter_ns()

    def elapsed():
        return (time.perf_counter_ns()-start)/1000

    with seed.branch() as vm:
        row["branch_us"] = elapsed()
        proc = vm.attach_process(process)
        prepared = {}
        t = 0
        if mode in ("private", "private-all"):
            t, prepared = timed(vm.prepare_writes, args.max_mib, workers=args.workers,
                                resident_only=mode == "private")
            require(0 < prepared["private_kib"]+prepared["skipped_kib"] <= args.max_mib * 1024, prepared)
        elif mode == "read":
            t, prepared = timed(vm.prefetch_memory, args.max_mib, workers=args.workers)
        row.update(prepare_us=t, private_kib=prepared.get("private_kib", 0), skipped_kib=prepared.get("skipped_kib", 0),
                   prefetched_kib=prepared.get("prefetched_kib", 0))
        out, err = bytearray(), bytearray()
        frames = 0
        while len(out) < args.bytes:
            require(elapsed()-t < 180e6, "build did not progress")
            part = proc.io(wait_ms=60000, shutdown=True, limit=262144)
            frames += 1
            if not out and part.stdout:
                row["first_us"] = elapsed()
            out.extend(part.stdout)
            err.extend(part.stderr)
            require(not part.done and len(err) < 1<<20, (part, err[-400:]))
        row["target_us"] = elapsed()
        io = {k:int(v) for k,v in (s.split(":") for s in Path(f"/proc/{vm.process.pid}/io")
                                   .read_text().splitlines())}
        fields = Path(f"/proc/{vm.process.pid}/stat").read_text().rsplit(")", 1)[1].split()
        metrics = vm.metrics()
        row.update(stdout_bytes=len(out), stderr_bytes=len(err), frames=frames,
                   stdout_sha256=hashlib.sha256(out).hexdigest(),
                   read_kib=io["read_bytes"]/1024, major_faults=int(fields[9]),
                   pss_kib=pss(vm), cpu_us=metrics["cpu_us"],
                   remote_tlb_flush=metrics.get("mmu", {}).get("remote_tlb_flush"),
                   faults_fixed=metrics.get("vcpu", {}).get("pf_fixed"))
        # A parallel build may print several TEST or GEN lines before a
        # compiler job writes again. Keep the same byte boundary and I/O
        # counters for every mode. Confirm actual compiler activity even
        # if it falls outside this prefix and account for the extra wait.
        markers = (b"  CC ", b"  AR ", b"  AS ", b"  LD ")
        row["verification_frames"] = 0
        while not any(marker in out for marker in markers):
            require(elapsed()-t < 180e6 and len(out)+len(err) <= 1 << 20,
                    f"no compiler activity: {out[:128]!r}")
            part = proc.io(wait_ms=60000, shutdown=True, limit=262144)
            row["verification_frames"] += 1
            out.extend(part.stdout)
            err.extend(part.stderr)
            require(not part.done and len(err) < 1<<20, (part, err[-400:]))
        row["confirmed_us"] = elapsed() if row["verification_frames"] else row["target_us"]
    row["through_close_us"] = elapsed()
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpus", type=int, default=12)
    parser.add_argument("--jobs", type=int, default=12)
    parser.add_argument("--memory", type=int, default=12288)
    parser.add_argument("--points", type=int, nargs="+", default=[310, 520, 611, 713, 831])
    parser.add_argument("--modes", nargs="+", choices=("lazy", "read", "private", "private-all"),
                        default=["lazy", "private"])
    parser.add_argument("--cache", nargs="+", choices=("warm", "evict"), default=["warm", "evict"])
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--max-mib", type=int, default=8192)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--bytes", type=int, default=80)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/resume-build.json")
    args = parser.parse_args()
    if (not all(1 <= i <= 32 for i in (args.cpus,args.jobs,args.workers,args.rounds))
            or not 1 <= args.max_mib <= 65536 or not 80 <= args.bytes <= 1024
            or args.points != sorted(set(args.points)) or len(args.points) > 10
            or min(args.points) < 1 or len(args.modes) != len(set(args.modes))
            or len(args.cache) != len(set(args.cache))):
        parser.error("use increasing capture points, unique modes and positive bounded counts")
    _, pinned = sources()
    run = Run(args.output, ["../bench/resume_build.py", "../bench/selfhost.py", "../bloodbox.py",
                            "vmlinux-smp", "gcc.sqfs", *["../"+p for p in (LOCK,*FILES,*pinned)]], __doc__)
    with ExitStack() as stack:
        seeds = capture(args, pinned, stack, run)
        for i, (point, count, seed, process) in enumerate(seeds):
            for cache in (args.cache if i%2 == 0 else args.cache[::-1]):
                results = {mode:[] for mode in args.modes}
                for n in range(args.rounds):
                    offset = (i+n) % len(args.modes)
                    for j, mode in enumerate(args.modes[offset:]+args.modes[:offset]):
                        try:
                            row = sample(args, seed, process, mode, cache)
                        except Exception as error:
                            run.data["incomplete_group"] = dict(after=point, cache=cache,
                                mode=mode, round=n, order=j, error=str(error)[:512], samples=results)
                            run.save()
                            raise
                        print(f"{count} {cache} {mode} {row['target_us']/1e6:.3f}s", flush=True)
                        results[mode].append(dict(row, round=n, order=j))
                for mode, rows in results.items():
                    run.record("resume-build", rows, cache=cache, mode=mode, target=args.bytes,
                               after=point, compiler_lines=count, workers=args.workers,
                               max_mib=args.max_mib, memory_mib=args.memory, cpus=args.cpus)
    run.finish()


if __name__ == "__main__":
    main()
