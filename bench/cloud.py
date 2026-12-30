#!/usr/bin/env python3
"""Boot pinned cloud images and branch a running SQLite WAL transaction over a guest console."""
import argparse
import base64
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from uuid import UUID, uuid4

from measure import Run, ROOT, pss, require, timed
from power import boot, command, fixture, validate
from bloodbox import System, Volume
from scripts.cloud_images import IMAGES

# A test-only service with a closed set of verbs. No SSH keys, passwords,
# host mounts, network peers or command-evaluation endpoint are provisioned.
UNIT = """[Unit]
Description=Bloodbox cloud disk test
After=local-fs.target systemd-user-sessions.service
Conflicts=serial-getty@ttyS0.service
[Service]
Type=simple
ExecStart=/usr/bin/python3 -u /usr/local/lib/bloodbox-cloud-test.py
StandardInput=tty-force
StandardOutput=tty
StandardError=tty
TTYPath=/dev/ttyS0
KillSignal=SIGHUP
TimeoutStopSec=5s
[Install]
WantedBy=multi-user.target
"""
BOOT = ("root=/dev/vda1 rootfstype=ext4 ds=nocloud quiet loglevel=3 "
        "systemd.show_status=false systemd.mask=systemd-networkd-wait-online.service")
NETWORK = "version: 2\nethernets: {}\n"
BASE = {"base": sha256(b"base").hexdigest()}


def content(name):
    return sha256(sha256(name.encode()).digest() * (1 << 17)).hexdigest()


def user_data(image, console="ttyS0"):
    require(console in ("ttyS0", "hvc0"), "choose a supported console")
    source = (ROOT / "bench/cloud_guest.py").read_text()
    extra = ""
    if image == IMAGES["ubuntu"]:
        module = base64.encodebytes((image.files/"vmgenid.ko").read_bytes()).decode("ascii")
        extra = f"base64 -d >/usr/local/lib/bloodbox-vmgenid.ko <<'DRIVER'\n{module}DRIVER"
    return f"""#!/bin/sh
set -eu
install -d -m 755 /usr/local/lib
{extra}
cat >/usr/local/lib/bloodbox-cloud-test.py <<'PYTHON'
{source}
PYTHON
cat >/etc/systemd/system/bloodbox-check.service <<'UNIT'
{UNIT.replace('ttyS0', console)}
UNIT
systemctl mask --now serial-getty@{console}.service
systemctl daemon-reload
systemctl enable bloodbox-check.service
systemctl --no-block start bloodbox-check.service
"""


def reply(vm, event):
    data = b"" if event == "ready" else (event + "\n").encode()
    log = vm.expect(b"BBX-ACK", data=data, timeout_ms=300000 if not data else 90000, poll_ms=100)
    for problem in (b"Kernel panic", b"I/O error", b"EXT4-fs error", b"BUG: soft lockup"):
        require(problem not in log, problem)
    matches = re.findall(rb"BBX-RESULT ([^\r\n]+)", log)
    require(len(matches) == 1, "invalid serial result")
    value = json.loads(matches[0])
    require(value["event"] == event, value)
    return value


def ready(vm, distro, cpus):
    info = reply(vm, "ready")
    print("booted", info, flush=True)
    require(info["os"] == distro and info["kernel"] == IMAGES[distro].release, info)
    require(info["cpus"] == cpus and info["hostname"] == "bb-cloud", info)
    require(info["seed"] == "nocloud" and "status: done" in info["state"], info)
    require(info["generation_driver"] and info["mode"] == "wal" and info["dbus"] == "active", info)
    require(info["root"] == "/dev/vda1 ext4" and not info["failed"], info)
    return str(UUID(info["boot"]))


def check_disk(stack, disk, committed):
    with System(fixture(stack, "ubuntu"), drives=[disk], cpus=2, memory=768) as reader:
        boot(reader, "ubuntu", 2)
        text = validate(reader, "e2fsck -fn /dev/vdb1")
        command(reader, "mount -o ro,noload /dev/vdb1 /mnt")
        # No replay is required after a clean shutdown. Also verify the
        # database survived past the WAL checkpoint, in a different machine.
        db = "/mnt/var/lib/bloodbox-cloud-test.db"
        command(reader, f"test -s {db} && test ! -s {db}-wal")
        result = command(reader, "sha256sum " + db).split()[0]
        require(re.fullmatch(r"[a-f0-9]{64}", result), result)
        command(reader, "umount /mnt")
        return {"e2fsck": text, "database_sha256": result, "rows": committed}


def exercise(report, distro, cpus, rounds, mode, storage, console):
    image = IMAGES[distro]
    print("Cloud", distro, cpus, mode, flush=True)
    generations, nonces = set(), set()
    rows = BASE | {"root": content("root")}
    branch_rows = BASE | {"branch": content("branch")}
    timings = []

    def generation(vm):
        info = vm.info()
        require(info["console"] == console, "console changed on restore")
        key = info["generation_id"]
        require(key not in generations, "generation ID reused")
        generations.add(key)

    def verify(vm, action, expected, tx, boot_id):
        value = reply(vm, action)
        require(value["rows"] == expected and value["transaction"] == tx, (expected, value))
        require(value["integrity"] == "ok" and value["boot"] == boot_id, value)
        nonce = UUID(value["nonce"])
        require(nonce not in nonces, "repeated guest random UUID")
        nonces.add(nonce)

    def halt(vm, action):
        end = vm.wait_halt(action + "\n", timeout_ms=120000)
        require(end.reason == ("reset" if action == "reboot" else "poweroff"), end.reason)
        require(end.accepted == len(action) + 1, end.accepted)

    with ExitStack() as stack:
        root = Volume.import_raw("cloud-" + uuid4().hex, image.raw)
        stack.callback(root.delete)
        seed = Volume.nocloud("seed-" + uuid4().hex, user_data=user_data(image, console), hostname="bb-cloud",
                              network_config=NETWORK)
        stack.callback(seed.delete)
        tag = "sql-" + uuid4().hex
        start = time.perf_counter_ns()
        with System(root, kernel=image.profile, drives=[seed], cpus=cpus, memory=1024,
                    boot_args=BOOT, disk_mode=mode, console=console) as vm:
            current = ready(vm, distro, cpus)
            first = (time.perf_counter_ns() - start) / 1000
            generation(vm)
            verify(vm, "root", rows, True, current)
            mark, _ = timed(vm.mark)
            for _ in range(rounds):
                verify(vm, "rollback", BASE, False, current)
                verify(vm, "branch", branch_rows, True, current)
                verify(vm, "commit", branch_rows, False, current)
                start = time.perf_counter_ns()
                vm.rewind()
                generation(vm)
                verify(vm, "fork", rows, True, current)
                timings.append(dict(rewind_to_read_us=(time.perf_counter_ns() - start)/1000,
                                    pss_kib=pss(vm)))
            vm.unmark()
            freeze, template = timed(vm.template, storage=storage)
            with template:
                for sample in timings:
                    start = time.perf_counter_ns()
                    with template.branch() as child:
                        generation(child)
                        verify(child, "fork", rows, True, current)
                        sample["branch_to_read_us"] = (time.perf_counter_ns() - start)/1000
                        verify(child, "rollback", BASE, False, current)
                        verify(child, "child", BASE | {"child": content("child")}, True, current)
                        verify(child, "commit", BASE | {"child": content("child")}, False, current)
                        sample["child_pss_kib"] = pss(child)
            verify(vm, "read", rows, True, current)
            save, _ = timed(vm.snapshot, tag)
            snapshot = next(s for s in vm.snapshots() if s.name == tag)
            stack.callback(snapshot.delete)
            verify(vm, "rollback", BASE, False, current)
            halt(vm, "poweroff")
        print("saved live WAL", distro, flush=True)
        start = time.perf_counter_ns()
        with snapshot.branch(disk_mode=mode) as restored:
            generation(restored)
            verify(restored, "fork", rows, True, current)
            resume = (time.perf_counter_ns() - start)/1000
            verify(restored, "commit", rows, False, current)
            halt(restored, "reboot")
            start = time.perf_counter_ns()
            restored.power_cycle()
            second = ready(restored, distro, cpus)
            reboot = (time.perf_counter_ns() - start)/1000
            generation(restored)
            require(second != current, "power cycle did not change boot ID")
            verify(restored, "read", rows, False, second)
            halt(restored, "poweroff")
            saved = restored.save_disk("verified-" + uuid4().hex)
            stack.callback(saved.delete)
        offline = check_disk(stack, saved, rows)
        report.record("cloud", timings, image=distro, kernel=image.release, cpus=cpus, memory=1024,
                      disk_mode=mode, storage=storage, console=console, first_ready_us=first, mark_us=mark, template_us=freeze,
                      durable_save_us=save, restore_to_read_us=resume, reboot_ready_us=reboot,
                      offline=offline, verified_uuids=len(nonces), generations=len(generations))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=IMAGES, default=list(IMAGES))
    parser.add_argument("--cpus", nargs="+", type=int, default=[1, 4])
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--console", choices=("ttyS0", "hvc0"), default="ttyS0")
    parser.add_argument("--disk-mode", choices=("file", "memory"), default="file")
    parser.add_argument("--storage", choices=("file", "memory"), default="file")
    parser.add_argument("--output", type=Path, default=ROOT / "bench/results/cloud.json")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 1000 or any(c < 1 or c > 32 for c in args.cpus):
        parser.error("use 1–1000 rounds and 1–32 CPUs")
    files = ["../bench/cloud.py", "../bench/cloud_guest.py", "../bench/power.py",
             "../bloodbox.py", "../sdk/serial.py", "../sdk/storage.py", "../sdk/nocloud.py",
             "../scripts/cloud_images.py", "systems/ubuntu.ext4", "kernels/ubuntu/vmlinuz"]
    for distro in args.images:
        image = IMAGES[distro]
        files.extend(str(p.relative_to(ROOT/"build")) for p in
                     (image.raw, image.files/"vmlinuz", image.files/"boot-initrd"))
        if distro == "ubuntu":
            files.append(str((image.files/"vmgenid.ko").relative_to(ROOT/"build")))
    report = Run(args.output, files, __doc__)
    for distro in args.images:
        for cpus in args.cpus:
            exercise(report, distro, cpus, args.rounds, args.disk_mode, args.storage, args.console)
    report.finish()


if __name__ == "__main__":
    main()
