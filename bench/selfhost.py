#!/usr/bin/env python3
"""Compile Bloodbox's Linux kernel inside an unprivileged GCC guest and boot the result.

Use only the repository's trusted, pinned inputs. The control process never
executes an artifact. Two disposable KVM guests boot the transferred ELF
from an isolated directory. The regular kernel and state are untouched.
"""
import argparse
from contextlib import ExitStack
import hashlib
import mmap
import os
from pathlib import Path
import re
import time

from launch import version
from measure import Box, ROOT, Run, pss, require, timed
import bloodbox


FILES = ("scripts/kernel.sh", "guest/device.c", "guest/cpuid.c", "guest/direct.h", "host/native/layout.h")
LOCK = "scripts/debian-builder.lock"


def sources():
    recipe = (ROOT / FILES[0]).read_text()
    release = re.search(r"^version=([0-9.]+)$", recipe, re.M)[1]
    archive = ".tools/linux-" + release + ".tar.xz"
    expected = re.search(r'echo "([0-9a-f]{64})  \$archive"', recipe)[1]
    pinned = {archive:expected}
    for row in (ROOT/LOCK).read_text().splitlines():
        sha, url = row.split()
        pinned[".tools/kernel-debs/"+Path(url).name] = sha
    for path, digest in pinned.items():
        with (ROOT/path).open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == digest, f"invalid input {path}")
    return release, pinned


def prepare(vm, pinned):
    vm.checked("exec", cmd="set -eu; test \"$(id -u)\" = 1000; mkdir -p .tools/kernel-debs tools scripts guest host/native")
    total = 0
    manifest = []
    for path in [*FILES, *pinned]:
        with (ROOT/path).open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            vm.put(path, data, max_bytes=300 << 20)
            total += len(data)
            manifest.append(hashlib.sha256(data).hexdigest()+"  "+path+"\n")
    vm.write("inputs", "".join(manifest))
    result = vm.checked("exec", cmd="""set -eu
sha256sum --quiet -c inputs
for f in .tools/kernel-debs/*.deb; do dpkg-deb -x "$f" tools; done
ln -sf /usr/lib/x86_64-linux-gnu/libelf.so.1 tools/usr/lib/x86_64-linux-gnu/libelf.so
gcc --version | head -n1
grep -c '^processor' /proc/cpuinfo
cat /proc/sys/kernel/random/boot_id
""", timeout_ms=120000)
    gcc, cpus, boot = result["stdout"].splitlines()
    require(int(cpus) == vm.cpus and "GCC" in gcc, result)
    return dict(input_bytes=total, gcc=gcc, cpus=int(cpus), builder_boot=boot)


ENV = dict(PATH="/workspace/tools/usr/bin:/usr/local/bin:/usr/bin:/bin",
           BISON_PKGDATADIR="/workspace/tools/usr/share/bison",
           CPATH="/workspace/tools/usr/include",
           LIBRARY_PATH="/workspace/tools/usr/lib/x86_64-linux-gnu")


def compile_guest(vm, proc, args, stack, capture=False, prefix=b""):
    start = time.monotonic()
    deadline = start + args.timeout
    log = bytearray(prefix)
    warnings = bytearray()
    checkpoint = None
    snapshot = 0
    boundary = {}
    at_capture = 0
    parts = 0
    last = -1
    while True:
        require(time.monotonic() < deadline, "guest compile deadline")
        part = proc.io(wait_ms=2000, shutdown=True, limit=262144)
        parts += 1
        log.extend(part.stdout)
        warnings.extend(part.stderr)
        require(len(log)+len(warnings) <= 16 << 20, "excessive build output")
        if part.done:
            break
        count = log.count(b"  CC      ")
        if capture and not checkpoint and count >= args.fork_at and part.running:
            at_capture = len(log)
            boundary["capture_compiler_lines"] = count
            boundary["compile_before_capture_us"] = (time.monotonic() - start)*1e6
            boundary["capture_before_pss_kib"] = pss(vm)
            if args.trim:
                boundary["trim_us"], _ = timed(vm.trim)
            snapshot, checkpoint = (timed(vm.seal_template) if args.storage == "sealed"
                                    else timed(vm.template, storage=args.storage))
            stack.enter_context(checkpoint)
            boundary["capture_after_pss_kib"] = pss(vm)
            boundary["checkpoint_allocated_kib"] = os.fstat(checkpoint._file.fileno()).st_blocks//2
            print(f"Captured {count} compiler lines, snapshot {snapshot/1e6:.3f}s", flush=True)
            if args.source_write_mib:
                elapsed, reply = timed(vm.prepare_writes, args.source_write_mib,
                                       workers=args.write_workers)
                require(0 < reply["private_kib"] <= args.source_write_mib * 1024, reply)
                boundary.update(write_prepare_us=elapsed, private_kib=reply["private_kib"])
                print(f"Prepared live source for writes in {elapsed/1e6:.3f}s", flush=True)
        if int(time.monotonic()-start)//30 != last:
            last = int(time.monotonic()-start)//30
            print(f"Elapsed {time.monotonic()-start:.1f}s, {count} C compilations, "
                  f"{pss(vm)/1024:.1f} MiB PSS", flush=True)
    duration = (time.monotonic()-start)*1e6
    require(part.code == 0, f"guest build exited {part.code}\n" +
            bytes(log[-1600:]+warnings[-3200:]).decode(errors="replace"))
    require(not capture or checkpoint, "never captured a live build")
    require(b"OBJCOPY vmlinux" in log and log.count(b"  CC      ") > 500, "incomplete build")
    info = vm.info()
    summary = dict(build_us=duration, snapshot_us=snapshot, compiler_lines=log.count(b"  CC      "),
                   readahead={k:info["readahead_"+k] for k in ("us","kib","scans")}, boundary=boundary,
                   output_bytes=len(log)-len(prefix), stderr_bytes=len(warnings),
                   stdout_sha256=hashlib.sha256(log).hexdigest(),
                   stderr_sha256=hashlib.sha256(warnings).hexdigest(), frames=parts,
                   pss_kib=pss(vm), warning_tail=warnings[-800:].decode(errors="replace"))
    return summary, checkpoint, bytes(log[:at_capture])


def collect(vm, row):
    proof = vm.checked("exec", cmd="""set -eu
sha256sum build/vmlinux
cat /proc/sys/kernel/random/boot_id
find .tools -name '*.o' -type f | wc -l
""", timeout_ms=120000)["stdout"].splitlines()
    digest = proof[0].split()[0]
    require(proof[1] == row["builder_boot"] and int(proof[2]) > 500, proof)
    start = time.perf_counter_ns()
    with vm.open_artifact("build/vmlinux") as stream:
        kernel = stream.read()
    require(kernel.startswith(b"\x7fELF") and hashlib.sha256(kernel).hexdigest() == digest, "ELF transfer")
    row.update(download_us=(time.perf_counter_ns()-start)/1000, kernel_bytes=len(kernel),
               kernel_sha256=digest, object_files=int(proof[2]))
    return kernel


def builder(args, pinned):
    rows = []
    with ExitStack() as stack:
        with Box("gcc", memory=args.memory, cpus=args.cpus, seedable=args.storage == "sealed",
                 ram_readahead=args.ram_readahead) as vm:
            upload, settings = timed(prepare, vm, pinned)
            print(f"Uploaded and verified {settings['input_bytes']} bytes in {upload/1e6:.3f}s", flush=True)
            allocation = 0
            if args.populate:
                allocation, reply = timed(vm.populate_memory, args.memory, workers=args.write_workers)
                require(reply["populated_kib"] == args.memory*1024, reply)
                print(f"Allocated {args.memory} MiB in {allocation/1e6:.3f}s", flush=True)
            with vm.popen(["bash", "scripts/kernel.sh"], env=dict(ENV, JOBS=str(args.jobs))) as proc:
                process_id = proc.id
                first, checkpoint, prefix = compile_guest(vm, proc, args, stack, capture=args.fork_at > 0)
            first.update(**settings, prepare_us=upload, populate_us=allocation, branch_us=0, kind="from-source")
            kernel = collect(vm, first)
            rows.append(first)
            print("Built", first["kernel_sha256"], flush=True)
        if checkpoint:
            # The source VMM and the original pipe handle are both gone.
            restore, branch = timed(checkpoint.branch)
            with branch, branch.attach_process(process_id) as proc:
                prepare_us = private_kib = prefetched_kib = 0
                if args.write_mib:
                    prepare_us, reply = timed(branch.prepare_writes, args.write_mib,
                                              workers=args.write_workers)
                    private_kib, prefetched_kib = reply["private_kib"], reply["prefetched_kib"]
                    require(0 < private_kib <= args.write_mib * 1024, reply)
                    print(f"Prepared {private_kib/1024:.1f} MiB in {prepare_us/1e6:.3f}s", flush=True)
                follow, _, _ = compile_guest(branch, proc, args, stack, prefix=prefix)
                follow.update(**settings, prepare_us=0, branch_us=restore, kind="from-live-checkpoint")
                follow.update(write_prepare_us=prepare_us, private_kib=private_kib,
                              prefetched_kib=prefetched_kib,
                              resume_through_build_us=restore+prepare_us+follow["build_us"])
                require(collect(branch, follow) == kernel, "restored build produced different kernel bytes")
                rows.append(follow)
            print("Restored compilation returned an identical ELF", flush=True)
    return rows, kernel


def boot(kernel, release, rounds):
    files = ("libbbchannel.so", "initrd", "alpine.sqfs", "ubuntu.sqfs")
    rows = []
    with version("bloodbox", files) as isolated:
        (isolated/"build/vmlinux").write_bytes(kernel)
        original = bloodbox.ROOT
        try:
            bloodbox.ROOT = isolated
            for _ in range(rounds):
                for image in ("alpine", "ubuntu"):
                    start = time.perf_counter_ns()
                    with Box(image, burst_us=64, transport="shared") as vm:
                        res = vm.checked("exec", cmd='uname -r; . /etc/os-release; echo "$ID"; id -u')
                        first = (time.perf_counter_ns()-start)/1000
                        require(res["stdout"].splitlines() == [release,image,"1000"], res)
                        vm.write("state", "base")
                        vm.mark()
                        vm.write("state", "branch")
                        require(vm.read("state") == "branch", "mutation")
                        vm.rewind()
                        require(vm.read("state") == "base", "rewind")
                        rows.append(dict(image=image, first_us=first, pss_kib=pss(vm)))
        finally:
            bloodbox.ROOT = original
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpus", type=int, default=8)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--memory", type=int, default=8192, help="builder memory in MiB")
    parser.add_argument("--timeout", type=int, default=2400, help="seconds for each live process")
    parser.add_argument("--fork-at", type=int, default=400, help="capture after N C files, 0 to skip")
    parser.add_argument("--storage", choices=("file", "memory", "sealed"), default="file",
                        help="copy into a file or memfd, or seal the initial guest RAM in place")
    parser.add_argument("--ram-readahead", action="store_true", help="batch faults during longer tool calls")
    parser.add_argument("--populate", action="store_true", help="allocate all RAM before starting the compiler")
    parser.add_argument("--trim", action="store_true", help="report unused guest RAM immediately before capture")
    parser.add_argument("--source-write-mib", type=int, default=0,
                        help="prepare this much RAM for writes by the source after sealing")
    parser.add_argument("--write-mib", type=int, default=0,
                        help="copy this much backed RAM privately before resuming the live build")
    parser.add_argument("--write-workers", type=int, choices=range(1,33), default=4)
    parser.add_argument("--rounds", type=int, default=4, help="fresh boots per OS")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/selfhost.json")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 32 or min(args.timeout,args.rounds) < 1 or args.fork_at < 0:
        parser.error("provide positive counts, 1..32 workers, nonnegative capture position")
    if args.storage == "sealed" and not args.fork_at:
        parser.error("sealing requires a live capture")
    if args.trim and not args.fork_at:
        parser.error("trim requires a live capture")
    if not 0 <= args.source_write_mib <= 65536 or (args.source_write_mib and args.storage != "sealed"):
        parser.error("preparing source writes requires a sealed capture and 0..65536 MiB")
    if not 0 <= args.write_mib <= 65536 or (args.write_mib and not args.fork_at):
        parser.error("use 0..65536 MiB and a live snapshot when preparing memory")
    release, pinned = sources()
    run = Run(args.output, ["../bench/selfhost.py", "../bloodbox.py", "vmlinux-smp", "gcc.sqfs",
                             "alpine.sqfs", "ubuntu.sqfs", *["../"+p for p in (LOCK,*FILES,*pinned)]], __doc__)
    rows, kernel = builder(args, pinned)
    # Each timeline does different work. Do not mix a partial compile with
    # a full build or invent zero-valued measurements for the missing part.
    for row in rows:
        run.record("linux-build", [row], kind=row["kind"], cpus=args.cpus,
                   memory_mib=args.memory, jobs=args.jobs, fork_at=args.fork_at,
                   storage=args.storage, ram_readahead=args.ram_readahead,
                   populate=args.populate, trim=args.trim,
                   source_write_mib=args.source_write_mib, write_mib=args.write_mib,
                   write_workers=args.write_workers if args.write_mib or args.source_write_mib or args.populate else 0)
    run.record("linux-boot", boot(kernel, release, args.rounds), release=release)
    run.finish()


if __name__ == "__main__":
    main()
