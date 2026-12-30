#!/usr/bin/env python3
"""Real init shutdown, reboot and filesystem verification without host filesystem mounts."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
from uuid import UUID, uuid4

from measure import ROOT, Run, pss, require, timed
from bloodbox import System, Volume


def command(vm, text):
    result = vm.shell(text, timeout_ms=60000)
    require(result["ok"], result)
    return result["stdout"].strip()


def boot(vm, distro, cpus):
    log = vm.expect(b"bb# ", timeout_ms=60000)
    for problem in (b"Kernel panic", b"I/O error", b"EXT4-fs error", b"recovery complete"):
        require(problem not in log, log[-1000:])
    require(b"BLOODBOX-CONSOLE" in log, log[-500:])
    require(int(command(vm, "nproc")) == cpus, "vCPU count changed on reboot")
    pid1 = command(vm, "cat /proc/1/comm")
    if distro == "ubuntu":
        require(pid1 == "systemd", pid1)
        require(command(vm, "systemctl is-system-running --wait") == "running", "systemd state")
    else:
        require(pid1 == "init", pid1)
    return str(UUID(command(vm, "cat /proc/sys/kernel/random/boot_id")))


def checksum(vm, path):
    return command(vm, "sha256sum " + path).split()[0]


def validate(vm, text):
    result = command(vm, text)
    require("Pass 5" in result and "journal recovery" not in result, result)
    return result.splitlines()[-1]


def fixture(stack, image):
    vol = Volume.import_raw("power-" + uuid4().hex, ROOT / "build/systems" / (image + ".ext4"))
    stack.callback(vol.delete)
    return vol


def sample(report, distro, kernel, cpus, mode, rounds):
    print(distro, kernel, cpus, mode, flush=True)
    records, ids, generations = [], set(), set()
    with ExitStack() as stack:
        root = fixture(stack, distro)
        data = Volume.create("extra-" + uuid4().hex, size_mib=64)
        stack.callback(data.delete)
        options = dict(kernel=kernel, memory=768 if kernel else 192, cpus=cpus, disk_mode=mode)
        with System(root, drives=[data], **options) as vm:
            current = boot(vm, distro, cpus)
            ids.add(current)
            generations.add(vm.info()["generation_id"])
            command(vm, "mount /dev/vdb /mnt")
            expected = sha256()
            seen_fds = None
            for i in range(rounds):
                marker = sha256(f"{distro}-{mode}-{cpus}-{i}".encode()).hexdigest()
                expected.update(marker.encode())
                # Do not run sync here. The OS is responsible for a clean shutdown.
                command(vm, f"set -e; printf %s {marker} >>/root/history; "
                            f"printf %s {marker} >>/mnt/history; echo in-memory >/run/transient")
                action = "reboot" if i % 2 == 0 else "poweroff"
                line = ("systemctl " if distro == "ubuntu" else "") + action + "\n"
                shutdown, stop = timed(vm.wait_halt, line, timeout_ms=60000)
                reason = "reset" if action == "reboot" else "poweroff"
                require(stop.reason == reason and stop.accepted == len(line), stop)
                require(not any(k in stop.data for k in (b"timed out", b"I/O error", b"EXT4-fs error")), stop)
                if i == rounds - 1:
                    exports = []
                    for j in (0, 1):
                        disk = vm.save_disk("checked-" + uuid4().hex, index=j)
                        stack.callback(disk.delete)
                        exports.append(disk)
                instance = vm.metrics()["instance"]
                cycle, _ = timed(vm.power_cycle)
                start, current = timed(boot, vm, distro, cpus)
                info = vm.info()
                generation = info["generation_id"]
                require(current not in ids and generation not in generations, "identity repeated")
                require(vm.metrics()["instance"] > instance, "VM was not replaced")
                ids.add(current)
                generations.add(generation)
                command(vm, "test ! -e /run/transient && mount /dev/vdb /mnt")
                require(checksum(vm, "/root/history") == checksum(vm, "/mnt/history") ==
                        expected.hexdigest(), "disk history diverged")
                descriptors = len(os.listdir(f"/proc/{vm.process.pid}/fd"))
                if seen_fds is not None:
                    require(descriptors == seen_fds, "descriptor count changed")
                seen_fds = descriptors
                records.append(dict(cycle=i+1, reason=reason, shutdown_us=shutdown, power_cycle_us=cycle,
                                    kernel_and_init_us=start, serial_bytes=len(stop.data), fds=descriptors,
                                    pss_kib=pss(vm), digest=expected.hexdigest()))
                print(" cycle", i + 1, reason, descriptors, "descriptors", flush=True)
        checks = []
        # The reader is a new machine. Both disks must pass read-only checks
        # before either filesystem is mounted, with journal replay disabled.
        with System(fixture(stack, "ubuntu"), drives=exports, cpus=2, memory=768) as reader:
            boot(reader, "ubuntu", 2)
            for letter in ("b", "c"):
                checks.append(validate(reader, f"e2fsck -fn /dev/vd{letter}"))
            for letter, path in (("b", "root/history"), ("c", "history")):
                command(reader, f"mount -o ro,noload /dev/vd{letter} /mnt")
                require(checksum(reader, "/mnt/" + path) == expected.hexdigest(), "export diverged")
                command(reader, "umount /mnt")
    report.record("power", records, image=distro, kernel=kernel or "fast", cpus=cpus,
                  disk_mode=mode, distinct_boot_ids=len(ids), generations=len(generations), offline=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--images", nargs="+", choices=("alpine", "ubuntu"), default=["alpine", "ubuntu"])
    parser.add_argument("--modes", nargs="+", choices=("memory", "file"), default=["memory", "file"])
    parser.add_argument("--output", type=Path, default=ROOT / "bench/results/power.json")
    args = parser.parse_args()
    if args.rounds < 1 or any(n < 1 or n > 32 for n in args.cpus):
        parser.error("use positive rounds and 1 to 32 CPUs")
    report = Run(args.output, ["vmlinux-system", "kernels/ubuntu/vmlinuz", "systems/alpine.ext4",
                              "systems/ubuntu.ext4", "../bench/power.py", "../sdk/serial.py",
                              "../bloodbox.py"], __doc__)
    for image in args.images:
        for mode in args.modes:
            for cpus in args.cpus:
                sample(report, image, None if image == "alpine" else "ubuntu", cpus, mode, args.rounds)
    report.finish()


if __name__ == "__main__":
    main()
