#!/usr/bin/env python3
"""Exercise large Linux guests with measured allocations and exact data checks.

Keep the allocated memory separate from the configured ceiling. Each MiB has
a unique marker. Every new timeline re-hashes the live process's full mapping.
The raw disk test uses a separate Alpine boot disk and bypasses the guest page
cache. No guest filesystem is mounted on the host.
"""
import argparse
import hashlib
import os
import random
import tempfile
import time
import uuid
from contextlib import ExitStack

if __package__:
    from .measure import Box, ROOT, Run, guest, pss, require, timed
else:
    from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import System, Volume


def tag():
    return "capacity-" + uuid.uuid4().hex


def expected(mib, epoch):
    sha = hashlib.sha256()
    block = bytes(range(256)) * 4096
    interior = block[8:-8]
    for i in range(mib):
        stamp = (i << 8 | epoch).to_bytes(8, "little")
        sha.update(stamp)
        sha.update(interior)
        sha.update(stamp)
    return sha.hexdigest()


WORKER = """
import hashlib, mmap, os, struct, sys
n = int(sys.argv[1])
size = 1 << 20
mem = mmap.mmap(-1, n * size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
pattern = bytes(range(256)) * 4096
for i in range(n):
    mem[i*size:(i+1)*size] = pattern
def show(cmd):
    if cmd != b'?':
        for i in range(n):
            word = (i << 8) | cmd[0]
            struct.pack_into('<Q', mem, i*size, word)
            struct.pack_into('<Q', mem, (i+1)*size-8, word)
    print(hashlib.sha256(mem).hexdigest(), flush=True)
show(b'A')
while (c := os.read(0, 1)) not in (b'', b'!'):
    show(c)
"""


def response(proc, cmd, digest):
    data = b""
    # A 4 GiB scan on a cold nested KVM host can need over 700 polls.
    # Each call keeps its normal guest deadline and VMM watchdog.
    until = time.monotonic() + 360
    longest = calls = 0
    while not data.endswith(b"\n"):
        start = time.perf_counter_ns()
        part = proc.io(cmd, wait_ms=250, limit=1024)
        longest = max(longest, time.perf_counter_ns() - start)
        calls += 1
        require(not part.stderr and part.running and part.accepted == len(cmd), part)
        data += part.stdout
        cmd = b""
        require(len(data) <= 65 and time.monotonic() < until, "RAM check failed to reply")
    require(data == (digest + "\n").encode(), (digest, data))
    return dict(polls=calls, max_poll_us=longest / 1000)


def config(vm, cpus, ram):
    lines = guest(vm, "nproc; uname -r; grep ^MemTotal /proc/meminfo; grep ^oom_kill /proc/vmstat").splitlines()
    require(len(lines) == 4 and int(lines[0]) == cpus and lines[-1] == "oom_kill 0", lines)
    total = int(lines[2].split()[1])
    require((ram * 1024 * 94 // 100 - 96 * 1024) <= total <= ram * 1024, lines)
    return dict(vcpus=cpus, release=lines[1], mem_total_kib=total)


def memory(kernel, cpus, ram, touched, prefetch=False, workers=2):
    hashes = {x: expected(touched, x) for x in b"ABC"}
    original, second, third = hashes.values()
    started = time.perf_counter_ns()
    with Box("python", cpus=cpus, memory=ram, kernel=kernel) as vm, ExitStack() as cleanup:
        row = config(vm, cpus, ram)
        row.update(launch_us=(time.perf_counter_ns()-started)/1000,
                   anonymous_mib=touched, idle_kib=pss(vm), sha256=list(hashes.values()),
                   balloon=vm.info().get("balloon"))

        def verify(target, proc, name, digest):
            if prefetch:
                row[name+"_prefetch_us"], reply = timed(target.prefetch_memory, workers=workers)
                row[name+"_prefetched_kib"] = reply["prefetched_kib"]
            row[name+"_hash_us"], checks = timed(response, proc, b"?", digest)
            row[name+"_polls"] = checks["polls"]
            row[name+"_max_poll_us"] = checks["max_poll_us"]
            row[name+"_through_hash_us"] = (row[name+"_us"] + row[name+"_hash_us"]
                                             + row.get(name+"_prefetch_us", 0))

        with vm.popen(["python", "-u", "-c", WORKER, str(touched)]) as p:
            row["write_verify_us"], _ = timed(response, p, b"", original)
            row["filled_kib"] = pss(vm)
            row["mark_us"], _ = timed(vm.mark)
            response(p, b"B", second)
            row["rewind_us"], _ = timed(vm.rewind)
            response(p, b"?", original)
            vm.unmark()
            name = tag()
            row["save_us"], saved = timed(vm.snapshot, name, track_changes=True)
            cleanup.callback(vm.delete, name)
            row.update(save_method=saved["snapshot_method"], tracking=saved["tracking"])
            response(p, b"B", second)
            checkpoint = tag()
            row["incremental_us"], delta = timed(vm.snapshot, checkpoint)
            cleanup.callback(vm.delete, checkpoint)
            row.update(delta_method=delta["snapshot_method"],
                       delta_ram_bytes=delta["ram_written_bytes"])
            item = next(s for s in vm.snapshots() if s.name == checkpoint)
            row["allocated_kib"] = (ROOT / "state" / item.filename).stat().st_blocks // 2
            row["template_us"], seed = timed(vm.template)
            with seed:
                row["branch_us"], branch = timed(seed.branch)
                with branch:
                    child = branch.attach_process(p.id)
                    verify(branch, child, "branch", second)
                    response(child, b"C", third)
                    row["branch_rewind_us"], _ = timed(branch.rewind)
                    response(child, b"?", second)
                    config(branch, cpus, ram)
            response(p, b"?", second)
            row["restore_us"], _ = timed(vm.restore, name)
            verify(vm, p, "restore", original)
            row["delta_restore_us"], _ = timed(vm.restore, checkpoint)
            verify(vm, p, "delta_restore", second)
            end = p.communicate(b"!", timeout_ms=120000)
            require(end.done and not end.code and not end.stdout and not end.stderr, end)
            config(vm, cpus, ram)
    row["full_hash_checks"] = 10
    return row


def shell(vm, cmd):
    reply = vm.shell(cmd, timeout_ms=120000)
    require(reply["ok"], reply)
    return reply["stdout"]


def checksum(letter):
    return hashlib.sha256(letter.encode()*4096).hexdigest()


def read_blocks(vm, letter, blocks):
    slots = " ".join(map(str, blocks))
    out = shell(vm, f"set -eu; for n in {slots}; do "
                    "dd if=/dev/vdb bs=4096 count=1 skip=$n iflag=direct 2>/dev/null | sha256sum; done")
    require(out.splitlines() == [checksum(letter) + "  -"]*len(blocks), out[:240])


def write_blocks(vm, letter, blocks):
    slots = " ".join(map(str, blocks))
    # BusyBox dd otherwise counts a short pipe read as the entire record.
    shell(vm, f"""set -eu; for n in {slots}; do
head -c 4096 /dev/zero | tr '\\000' {letter} | dd of=/dev/vdb bs=4096 iflag=fullblock count=1 seek=$n oflag=direct conv=notrunc,fsync 2>/dev/null
done""")
    read_blocks(vm, letter, blocks)


def sweep(vm, last, cycles):
    out = shell(vm, f"""set -eu; i=0
while test $i -lt {cycles}; do
 i=$((i+1))
 for c in E B; do
   [ "$c" = "E" ] && h={checksum("E")} || h={checksum("B")}
   head -c 4096 /dev/zero | tr '\\000' "$c" | dd of=/dev/vdb bs=4096 iflag=fullblock count=1 seek={last} oflag=direct conv=notrunc,fsync 2>/dev/null
   got=$(dd if=/dev/vdb bs=4096 count=1 skip={last} iflag=direct 2>/dev/null | sha256sum)
   test "$h  -" = "$got"
 done
done
echo "$i done"
""")
    require(out.strip() == f"{cycles} done", out[:240])


def raw_blocks(drive, size, blocks, letter):
    # Check opaque sectors and at least one untouched hole on the host.
    with (ROOT / "state" / drive.filename).open("rb") as f:
        fd = f.fileno()
        require(os.fstat(fd).st_size == size << 20, "wrong disk size")
        require(all(os.pread(fd, 4096, pos*4096) == letter.encode()*4096
                    for pos in blocks), "incorrect sector in published disk")
        require(os.pread(fd, 4096, 17*4096) == bytes(4096), "unchanged hole overwritten")
        return os.fstat(fd).st_blocks // 2


def raw_disk(kernel, cpus, size, cycles, mode, ram=768):
    last = (size << 8) - 1
    # Cover adjacent words and directories in sparse page maps, including
    # a partially populated final word. Keep block 17 clean.
    rng = random.Random(1355)
    blocks = sorted({i for i in (0, 1, 63, 64, 65, 255, 256, 4095, 4096, 4097, 8191, 8192,
                                 last//2, last-63, last-1, last, *rng.sample(range(18, last), 24))
                     if i <= last})
    with ExitStack() as cleanup:
        root = Volume.import_raw(tag(), ROOT/"build/systems/alpine.ext4")
        cleanup.callback(root.delete)
        with tempfile.NamedTemporaryFile(dir=ROOT/"build") as src:
            src.truncate(size << 20)
            for block in blocks:
                require(os.pwrite(src.fileno(), b"A"*4096, block*4096) == 4096, "short input")
            drive = Volume.import_raw(tag(), src.name)
        cleanup.callback(drive.delete)
        vm = cleanup.enter_context(System(root, kernel=kernel, memory=ram, cpus=cpus,
                                          drives=[drive], disk_mode=mode))
        vm.expect(b"bb# ", timeout_ms=60000)
        meta = vm.info()
        require(meta["drive_sizes_mib"] == [128, size] and meta["private_disk"] == (mode == "memory"), meta)
        require(shell(vm, "nproc").strip() == str(cpus), "missing core in whole-system guest")
        read_blocks(vm, "A", blocks)
        result = dict(last_block=last, far_writes=cycles*2, verified_blocks=len(blocks))
        result["sweep_us"], _ = timed(sweep, vm, last, cycles)
        write_blocks(vm, "C", blocks)
        result["before_mark_kib"] = pss(vm)
        result["mark_us"], _ = timed(vm.mark)
        result["marked_kib"] = pss(vm)
        write_blocks(vm, "B", blocks)
        result["rewind_us"], _ = timed(vm.rewind)
        vm.unmark()
        read_blocks(vm, "C", blocks)
        checkpoint = tag()
        result["save_us"], _ = timed(vm.snapshot, checkpoint)
        cleanup.callback(vm.delete, checkpoint)
        with vm.template() as seed, seed.branch() as branch:
            read_blocks(branch, "C", blocks)
            write_blocks(branch, "D", blocks)
            export = branch.save_disk(tag(), index=1)
            cleanup.callback(export.delete)
            branch.rewind()
            read_blocks(branch, "C", blocks)
        write_blocks(vm, "E", blocks)
        result["restore_us"], _ = timed(vm.restore, checkpoint)
        read_blocks(vm, "C", blocks)
        require(shell(vm, "grep ^oom_kill /proc/vmstat").strip() == "oom_kill 0", "guest OOM")
        result["export_kib"] = raw_blocks(export, size, blocks, "D")
        result["original_kib"] = raw_blocks(drive, size, blocks, "A")
        return result


def data_volume(kernel, cpus, size, ram=768):
    """The compact kernel uses a native data path independent of System's Virtio."""
    with ExitStack() as cleanup:
        base = Volume.create(tag(), size)
        cleanup.callback(base.delete)
        with Box(volume=base, disk_mode="memory", cpus=cpus, memory=ram, kernel=kernel) as vm:
            meta = config(vm, cpus, ram)
            free = int(guest(vm, "df -Pk /data | tail -1").split()[1])
            require(free >= size*1024*8//10, free)
            meta["filesystem_kib"] = free
            guest(vm, "dd if=/dev/zero of=/data/blob bs=1M count=16 conv=fsync 2>/dev/null")
            vm.mark()
            guest(vm, "printf lost >/data/blob; sync")
            vm.rewind()
            vm.unmark()
            digest = hashlib.sha256(bytes(16 << 20)).hexdigest()
            require(guest(vm, "sha256sum /data/blob").split()[0] == digest, "rewound file changed")
            child = Volume(tag())
            meta["publish_us"], _ = timed(vm.save_volume, child.name)
            cleanup.callback(child.delete)
        with Box("ubuntu", volume=child, cpus=cpus, memory=ram, kernel=kernel) as other:
            require(guest(other, "sha256sum /data/blob").split()[0] == digest, "published file changed")
            config(other, cpus, ram)
        return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=int, default=65536)
    parser.add_argument("--allocated-mib", type=int, default=256)
    parser.add_argument("--prefetch", action="store_true", help="prepare translations before large scans")
    parser.add_argument("--prefetch-workers", type=int, choices=range(1, 33), default=2)
    parser.add_argument("--cpus", type=int, default=32, choices=range(1, 33))
    parser.add_argument("--volume-mib", type=int, default=131072)
    parser.add_argument("--cycles", type=int, default=256)
    parser.add_argument("--kernels", nargs="+", choices=["fast", "ubuntu"], default=["fast", "ubuntu"])
    parser.add_argument("--cases", nargs="+", choices=["memory", "disk", "ext4"],
                        default=["memory", "disk", "ext4"])
    parser.add_argument("--output", default=ROOT/"bench/results/capacity.json")
    args = parser.parse_args()
    if not (512 <= args.mib <= 65536 and 1 <= args.allocated_mib <= args.mib//2
            and 32 <= args.volume_mib <= 131072 and 1 <= args.cycles <= 1024):
        parser.error("check RAM, touched pages, disk capacity and cycles")
    files = ["vmlinux-smp", "vmlinux-storage", "vmlinux-system", "alpine.sqfs",
             "ubuntu.sqfs", "python.sqfs", "systems/alpine.ext4"]
    if "ubuntu" in args.kernels:
        files += ["kernels/ubuntu/vmlinuz", "kernels/ubuntu/initrd"]
    run = Run(args.output, files, __doc__)
    for name in args.kernels:
        kernel = None if name == "fast" else name
        opts = dict(kernel=name, cpus=args.cpus)
        if "memory" in args.cases:
            result = memory(kernel, args.cpus, args.mib, args.allocated_mib, args.prefetch,
                            args.prefetch_workers)
            run.record("memory", [result], **opts, configured_mib=args.mib, prefetch=args.prefetch,
                       prefetch_workers=args.prefetch_workers if args.prefetch else 0)
        if "disk" in args.cases:
            for mode in ("file", "memory"):
                result = raw_disk(kernel, args.cpus, args.volume_mib, args.cycles, mode)
                run.record("disk", [result], **opts, capacity_mib=args.volume_mib, mode=mode)
        if "ext4" in args.cases:
            run.record("data", [data_volume(kernel, args.cpus, args.volume_mib)],
                       **opts, capacity_mib=args.volume_mib)
    run.finish()


if __name__ == "__main__":
    main()
