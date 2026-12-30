#!/usr/bin/env python3
"""Exercise Docker entirely inside an offline KVM guest and verify a second boot.

Run after make containers storage. No host Docker installation is used.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from pathlib import Path
import uuid

from measure import Box, ROOT, Run, guest, pss, require, timed
from bloodbox import Volume
from stress import memory_check


def check(r, expected=None):
    require(r["ok"] and not r["timed_out"] and not r["stdout_truncated"]
            and not r["stderr_truncated"], (r["code"], r.get("error"), r["stderr"][-1500:]))
    if expected is not None:
        require(r["stdout"] == expected, (expected, r["stdout"]))
    return r["stdout"]


def load(vm, suite):
    engine = vm.containers
    info = engine.info()
    require(info["NCPU"] == vm.cpus and info["Driver"] == "overlay2" and
            str(info["CgroupVersion"]) == "2", "unexpected Docker configuration")
    a, alpine = timed(engine.load, "alpine")
    b, ubuntu = timed(engine.load, "ubuntu")
    suite.record("images", [dict(alpine_us=a, ubuntu_us=b, pss_kib=pss(vm))],
                 docker=info["ServerVersion"], driver=info["Driver"], vcpus=vm.cpus,
                 memory_mib=vm.memory, kernel=info["KernelVersion"])
    return alpine, ubuntu


def build(vm, suite, images):
    alpine, ubuntu = images
    tag = "bloodbox/fixture:latest"
    guest(vm, "mkdir context")
    vm.write("context/Dockerfile", f"""FROM {alpine} AS build
COPY input /input
RUN sha256sum /input | cut -d' ' -f1 >/digest
FROM {ubuntu}
COPY --from=build /digest /digest
ENTRYPOINT ["/bin/cat", "/digest"]
""")
    samples = []
    first = bytes(range(256))*4096
    for data in (first, first, first+b"revised"):
        vm.put("context/input", data)
        took, reply = timed(vm.containers.build, tag, context="context")
        check(reply)
        expected = hashlib.sha256(data).hexdigest()+"\n"
        ran, result = timed(vm.containers.run, tag, user="1000:1000", read_only=True)
        check(result, expected)
        samples.append(dict(build_us=took, run_us=ran, digest=expected.strip(), **memory_check(vm)))
    require(samples[0]["digest"] == samples[1]["digest"] != samples[2]["digest"], "stale build cache")
    suite.record("multistage", samples, stages=["initial", "unchanged", "changed"])
    vm.containers.remove_image(tag)


def cohort(vm, suite, images, count, concurrency, mib):
    checksums = {}
    samples = []
    for pos in range(0, count, concurrency):
        distribution = ("alpine", "ubuntu")[(pos // concurrency) % 2]
        image = images[(pos // concurrency) % 2]
        commands, expected = [], []
        for i in range(pos, min(pos+concurrency, count)):
            fname = f"/data/job-{i:04d}"
            token = f"{distribution}-{i}:"
            letter = chr(ord("A") + (i % 26))
            digest = hashlib.sha256(token.encode())
            for _ in range(mib):
                digest.update(letter.encode()*(1 << 20))
            expected.append(f"{digest.hexdigest()}  {fname}\n")
            checksums[fname] = digest.hexdigest()
            commands.append(f"""set -eu
. /etc/os-release
test "$ID" = {distribution}
test "$(id -u)" = 1000
test "$(cat /sys/fs/cgroup/memory.max)" = 100663296
test "$(cat /sys/fs/cgroup/pids.max)" = 48
test "$(cat /sys/fs/cgroup/cpu.max)" = "100000 100000"
grep -q 'NoNewPrivs:.*1' /proc/self/status
test "$(ls /sys/class/net)" = lo
printf %s '{token}' >{fname}
head -c {mib<<20} /dev/zero | tr '\\000' {letter} >>{fname}
sync
sha256sum {fname}""")
        took, results = timed(vm.containers.run_many, image, commands, concurrency=concurrency,
                              cpus=1, pids=48, memory=96, user="1000:1000", read_only=True, data="rw",
                              timeout_ms=120000)
        require(len(results) == len(commands), "lost results")
        for r, line in zip(results, expected):
            check(r, line)
        require(not vm.containers.list(all=True), "leaked containers")
        samples.append(dict(wave_us=took, jobs=len(results), distribution=distribution,
                            containers_per_s=len(results)*1e6/took, pss_kib=pss(vm), **memory_check(vm)))
        print("wave", len(samples), distribution, len(results), "verified", flush=True)
    suite.record("concurrent", samples, concurrency=concurrency, file_mib=mib)
    return checksums


def alive(vm, ids, value):
    for identifier in ids:
        job = vm.containers.get(identifier)
        require(job.inspect()["State"]["Running"], "lost live container")
        check(job.exec("cat /checkpoint"), value+"\n")


def replace(vm, ids, value):
    for identifier in ids:
        job = vm.containers.get(identifier)
        check(job.exec(f"echo {value} >/checkpoint; cat /checkpoint"), value+"\n")


def live(vm, suite, images, cycles, branches):
    with ExitStack() as stack:
        jobs = [stack.enter_context(vm.containers.start(image, "exec sleep 7200")) for image in images]
        ids = [job.id for job in jobs]
        for job in jobs:
            job.pause()
            require(job.inspect()["State"]["Paused"], "pause failed")
            job.resume()
        replace(vm, ids, "stable")
        vm.trim()
        name = "dc-" + uuid.uuid4().hex
        took, snapshot = timed(vm.snapshot, name)
        stack.callback(vm.delete, name)
        require(snapshot["durable"], snapshot)
        vm.mark()
        samples = []
        for i in range(cycles):
            replace(vm, ids, f"v{i}")
            reset, _ = timed(vm.rewind)
            verify, _ = timed(alive, vm, ids, "stable")
            samples.append(dict(rewind_us=reset, verify_us=verify, **memory_check(vm)))
        vm.unmark()
        suite.record("live_rewind", samples, containers=len(ids), snapshot_us=took)
        with vm.template() as seed:
            def branch(i):
                duration, child = timed(seed.branch)
                with child:
                    alive(child, ids, "stable")
                    replace(child, ids, f"branch{i}")
                    child.containers.get(ids[0]).remove()
                    require(len(child.containers.list()) == 1, "wrong branch-local removal")
                    restored, _ = timed(child.rewind)
                    alive(child, ids, "stable")
                    return dict(branch_us=duration, reset_us=restored, **memory_check(child))
            with ThreadPoolExecutor(max_workers=2) as pool:
                forks = list(pool.map(branch, range(branches)))
        alive(vm, ids, "stable")
        replace(vm, ids, "discarded")
        restored, _ = timed(vm.restore, name)
        alive(vm, ids, "stable")
        suite.record("live_forks", forks, containers=len(ids), snapshot_restore_us=restored)
        for job in jobs:
            job.restart()
            check(job.exec("cat /checkpoint"), "stable\n")
        alive(vm, ids, "stable")
    require(not vm.containers.list(all=True), "leaked live container")


def verify(vm, checksums):
    result = guest(vm, "sha256sum /data/job-*", timeout_ms=120000, limit=262144)
    actual = {f:d for d,f in (line.split() for line in result.splitlines())}
    require(checksums == actual, "disk content mismatch")
    return dict(files=len(actual), **memory_check(vm))


def discard(volume):
    if volume in Volume.list():
        volume.delete()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containers", type=int, default=128)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--cpus", type=int, default=8)
    parser.add_argument("--mib", type=int, default=2)
    parser.add_argument("--cycles", type=int, default=8)
    parser.add_argument("--branches", type=int, default=8)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/docker.json")
    args = parser.parse_args()
    require(1 <= args.concurrency <= 8 and 1 <= args.cpus <= 32 and 2 <= args.containers <= 1024
            and min(args.mib, args.cycles, args.branches) >= 1 and args.containers*args.mib <= 4096,
            "invalid size, job count or CPU count")
    suite = Run(args.output, ["vmlinux-containers", "initrd-containers", "docker.sqfs",
                "vmlinux-storage", "ubuntu.sqfs"], "No host Docker socket. Offline, guest-local "
                "overlay2 daemon, two root images, two-stage builds and bounded containers. "
                "Every concurrent container writes and checks a file. An independent Ubuntu boot "
                "reads the exported ext4 drive after the Docker VM is destroyed.")
    with ExitStack() as stack:
        capacity = max(128, args.containers*args.mib*3//2+64)
        volume = Volume.create("docker-" + uuid.uuid4().hex, capacity)
        stack.callback(discard, volume)
        with Box("docker", memory=3072, cpus=args.cpus, docker=True, volume=volume) as vm:
            images = load(vm, suite)
            build(vm, suite, images)
            checksums = cohort(vm, suite, images, args.containers, args.concurrency, args.mib)
            live(vm, suite, images, args.cycles, args.branches)
            before = verify(vm, checksums)
            saved = Volume("docker-" + uuid.uuid4().hex)
            stack.callback(discard, saved)
            publish, _ = timed(vm.save_volume, saved.name)
        volume.delete()
        with Box("ubuntu", volume=saved, memory=512, cpus=4) as independent:
            after = verify(independent, checksums)
        suite.record("disk", [before, after], checksums=checksums, publish_us=publish)
    suite.finish()


if __name__ == "__main__":
    main()
