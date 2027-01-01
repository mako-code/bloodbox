#!/usr/bin/env python3
"""Direct VMM baselines using the same read-only filesystem and guest agent.

    python3 bench/firecracker_bench.py --boots 20 --calls 200 --image alpine

Prints one JSON object on stdout. *_us values are raw samples in microseconds.
cold_us:  from just before the Firecracker process is spawned until the reply to
          the first /bin/sh -c 'printf ready' is checked. One sample per boot.
exec_us, edit_us, read_us: round trips over one vsock or virtio-serial channel.
pss_kib:  median over boots of Firecracker's PSS, idle after that first command.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from workload import replay
from checkpoints import benchmark as checkpoint_benchmark

VERSION = "1.19.0"
SHA256 = "400ed33374acad0ab938d0462bfcc4b86a972ea0ae36c8caaab2cf9dc9df5d4a"
RELEASES = {VERSION: SHA256,
            "1.12.0": "392b5f7e4bf12871d1e8377a60ed3b384a46bc2f7d3771caf202aa7a63e32676"}
ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / ".tools/fc"
BUILD = ROOT / "build/fc"
CH_BINARY = ROOT / ".tools/ch/v55.0"
PORT = 5000  # must match firecracker_init.c
READY = "printf ready"
EDIT = "printf bloodbox > /tmp/agent.txt && cat /tmp/agent.txt"
BOOT_ARGS = ("reboot=k panic=-1 nomodule i8042.noaux i8042.nomux i8042.dumbkbd "
             "swiotlb=noforce rdinit=/init ")


def firecracker(version=VERSION):
    expected = RELEASES[version]
    name = f"firecracker-v{version}-x86_64"
    url = ("https://github.com/firecracker-microvm/firecracker/releases/download/"
           f"v{version}/{name}.tgz")
    TOOLS.mkdir(parents=True, exist_ok=True)
    binary = TOOLS / name
    if binary.exists():
        return binary
    archive = TOOLS / f"{name}.tgz"
    if not archive.exists():
        part = archive.with_suffix(".part")
        with urllib.request.urlopen(url, timeout=60) as src, part.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        part.rename(archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        raise RuntimeError(f"checksum mismatch: {archive}")
    with tarfile.open(archive) as tar:
        data = tar.extractfile(f"release-v{version}-x86_64/{name}").read()
    part = binary.with_suffix(".part")
    part.write_bytes(data)
    part.chmod(0o755)
    part.rename(binary)
    return binary


def initrd(*, stress=False):
    source = ROOT / "bench/firecracker_init.c"
    target = BUILD / ("stress.cpio" if stress else "initrd.cpio")
    if target.exists() and target.stat().st_mtime_ns > source.stat().st_mtime_ns:
        return target
    with tempfile.TemporaryDirectory(dir=BUILD, prefix="initrd-") as tmp:
        subprocess.run(["musl-gcc", "-static", "-Os", "-s", "-Wall", "-Wextra",
                        "-idirafter", "/usr/include",
                        "-idirafter", "/usr/include/x86_64-linux-gnu",
                        *(["-DBB_STRESS"] if stress else []), "-o", f"{tmp}/init", source], check=True, stdout=sys.stderr)
        with open(f"{tmp}/cpio", "wb") as out:
            subprocess.run(["cpio", "-o", "-H", "newc", "-R", "0:0", "--quiet"],
                           cwd=tmp, input=b"init\n", stdout=out, check=True)
        os.replace(f"{tmp}/cpio", target)
    return target


class VM:
    serial = False

    def __init__(self, binary, ramdisk, image, memory, debug=False):
        self.process = self.stream = None
        self.dir = Path(tempfile.mkdtemp(dir=BUILD, prefix="run-"))
        self.log = self.dir / "firecracker.log"
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.dir / f"v.sock_{PORT}"))
        self.listener.listen(1)
        console = "console=ttyS0" if debug else "quiet loglevel=0 8250.nr_uarts=0"
        config = {
            "boot-source": {"kernel_image_path": str(ROOT / "build/vmlinux"),
                            "initrd_path": str(ramdisk),
                            "boot_args": BOOT_ARGS + console},
            "machine-config": {"vcpu_count": 1, "mem_size_mib": memory},
            "drives": [{"drive_id": "image", "path_on_host": str(image),
                        "is_root_device": False, "is_read_only": True}],
            "vsock": {"guest_cid": 3, "uds_path": "v.sock"},
        }
        (self.dir / "vm.json").write_text(json.dumps(config))
        self.command = [str(binary), "--no-api", "--config-file", "vm.json"]

    def boot(self, command=READY, expected=b"ready"):
        """Start the process and return the time to the first command result."""
        with self.log.open("wb") as log:
            start = time.perf_counter_ns()
            self.process = subprocess.Popen(
                self.command, cwd=self.dir, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.listener.settimeout(0.25)
        deadline = time.monotonic() + 15
        while True:
            try:
                self.stream, _ = self.listener.accept()
                break
            except TimeoutError:
                if self.process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("guest did not connect") from None
        self.stream.settimeout(15)
        if self.serial and self.receive(1) != b"V":
            raise RuntimeError("guest serial handshake failed")
        self.check(b"x", command, expected)
        return (time.perf_counter_ns() - start) / 1000

    def receive(self, size):
        data = b""
        while len(data) < size:
            chunk = self.stream.recv(size - len(data))
            if not chunk:
                raise RuntimeError("guest closed the stream")
            data += chunk
        return data

    def call(self, op, text):
        payload = text.encode()
        self.stream.sendall(struct.pack("<cI", op, len(payload)) + payload)
        status, out, err = struct.unpack("<iII", self.receive(12))
        body = self.receive(out + err)
        return status, body[:out], body[out:]

    def check(self, op, text, expected):
        result = self.call(op, text)
        if result != (0, expected, b""):
            raise RuntimeError(f"{text!r}: expected {expected!r}, got {result!r}")

    def execute(self, cmd):
        status, out, err = self.call(b"x", cmd)
        if status != 0 or err:
            raise RuntimeError((cmd, status, err))
        return out.decode()

    def sample(self, count, op, text, expected):
        samples = []
        self.check(op, text, expected)
        for _ in range(count):
            start = time.perf_counter_ns()
            self.check(op, text, expected)
            samples.append((time.perf_counter_ns() - start) / 1000)
        return samples

    def pss(self):
        """Idle PSS in KiB, or None if the host does not let us read it."""
        time.sleep(0.25)
        try:
            text = Path(f"/proc/{self.process.pid}/smaps_rollup").read_text()
        except OSError:
            return None
        return next((int(line.split()[1]) for line in text.splitlines()
                     if line.startswith("Pss:")), None)

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
        if self.stream is not None:
            self.stream.close()
        self.listener.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class Qemu(VM):
    serial = True

    def __init__(self, binary, ramdisk, image, memory, debug=False):
        super().__init__(binary, ramdisk, image, memory, debug)
        self.log = self.dir / "qemu.log"
        console = "console=ttyS0,115200" if debug else "quiet loglevel=0 8250.nr_uarts=0"
        self.command = [
            binary, "-machine", "microvm,accel=kvm,acpi=off,auto-kernel-cmdline=on",
            "-cpu", "host", "-smp", "1", "-m", f"{memory}M",
            "-no-reboot", "-nodefaults", "-display", "none", "-monitor", "none",
            "-serial", "stdio" if debug else "none", "-net", "none",
            "-kernel", str(ROOT / "build/vmlinux"), "-initrd", str(ramdisk),
            "-append", BOOT_ARGS + "noapic bench_serial=1 " + console,
            "-drive", f"id=rootfs,file={image},format=raw,if=none,readonly=on",
            "-device", "virtio-blk-device,drive=rootfs",
            "-device", "virtio-serial-device,id=vserial",
            "-chardev", f"socket,id=channel,path=v.sock_{PORT}",
            "-device", "virtserialport,chardev=channel,name=org.bloodbox.bench",
            "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
        ]


class Libkrun(VM):
    serial = True

    def __init__(self, binary, ramdisk, image, memory, debug=False):
        super().__init__(binary, ramdisk, image, memory, debug)
        self.log = self.dir / "libkrun.log"
        console = "console=ttyS0,115200" if debug else "quiet loglevel=0 8250.nr_uarts=0"
        self.command = [str(binary), str(ROOT / "build/vmlinux"), str(ramdisk), str(image),
                        str(memory), BOOT_ARGS + "noapic bench_serial=1 bench_krun=1 " + console]


class CloudHypervisor(VM):
    def __init__(self, binary, ramdisk, image, memory, debug=False):
        super().__init__(binary, ramdisk, image, memory, debug)
        self.log = self.dir / "cloud-hypervisor.log"
        console = "console=ttyS0,115200" if debug else "quiet loglevel=0 8250.nr_uarts=0"
        self.command = [
            str(binary), "--cpus", "boot=1", "--memory", f"size={memory}M",
            "--kernel", str(ROOT / "build/vmlinux-pci"), "--initramfs", str(ramdisk),
            "--cmdline", BOOT_ARGS + console, "--console", "off",
            "--serial", "tty" if debug else "off",
            "--disk", f"path={image},readonly=on,num_queues=1,image_type=raw",
            "--vsock", "cid=3,socket=v.sock",
        ]


@contextlib.contextmanager
def launched(vm, debug):
    try:
        yield vm.boot()
    except Exception:
        if vm.log.exists():
            sys.stderr.write(vm.log.read_text(errors="replace")[-8000:])
        raise
    else:
        if debug:
            sys.stderr.write(vm.log.read_text(errors="replace"))
    finally:
        vm.close()


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main():
    parser = argparse.ArgumentParser(description="KVM baseline benchmark")
    parser.add_argument("--runtime", choices=["firecracker", "qemu", "cloud-hypervisor", "libkrun"],
                        default="firecracker")
    parser.add_argument("--boots", type=positive, default=20)
    parser.add_argument("--calls", type=positive, default=200)
    parser.add_argument("--image", choices=("alpine", "ubuntu"), default="alpine")
    parser.add_argument("--memory-mib", type=positive, default=64)
    parser.add_argument("--no-restore", action="store_true", help="skip the second VM for save/restore")
    parser.add_argument("--debug", action="store_true",
                        help="guest serial console on stderr; slows cold_us")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    BUILD.mkdir(parents=True, exist_ok=True)
    if args.runtime == "qemu":
        runtime, binary = Qemu, "qemu-system-x86_64"
    elif args.runtime == "cloud-hypervisor":
        runtime, binary = CloudHypervisor, CH_BINARY
    elif args.runtime == "libkrun":
        runtime, binary = Libkrun, ROOT / "build/bb-krun"
    else:
        runtime, binary = VM, firecracker()
    ramdisk = initrd()
    image = ROOT / f"build/{args.image}.sqfs"
    parts = subprocess.run([binary, "--version"], capture_output=True, text=True,
                           check=True).stdout.split()
    version = parts[3] if runtime is Qemu else parts[1].lstrip("v")
    if runtime is VM and version != VERSION:
        raise RuntimeError(f"unexpected Firecracker version {version}")

    result = {"tool": args.runtime, "version": version, "image": args.image,
              "memory_mib": args.memory_mib, "cold_us": []}
    pss = []
    for index in range(args.boots):
        vm = runtime(binary, ramdisk, image, args.memory_mib, args.debug)
        with launched(vm, args.debug) as cold:
            result["cold_us"].append(cold)
            pss.append(vm.pss())
            if index == args.boots - 1:
                calls = args.calls
                result["exec_us"] = vm.sample(calls, b"x", READY, b"ready")
                result["edit_us"] = vm.sample(calls, b"x", EDIT, b"bloodbox")
                result["read_us"] = vm.sample(calls, b"r", "/tmp/agent.txt", b"bloodbox")
                result["agent_us"] = replay(args.boots, vm.execute)
    if all(pss):
        result["pss_kib"] = statistics.median(pss)
        result["idle_pss_kib"] = pss
    if not args.no_restore and runtime is not Libkrun:
        # Keep the no-API cold launch intact. Run a second set of VMs
        # with management sockets for the lifecycle comparison.
        saves, resumes, synced, allocated = [], [], [], []
        for _ in range(args.boots):
            vm = runtime(binary, ramdisk, image, args.memory_mib, args.debug)
            try:
                save, resume, flushed, kib = checkpoint_benchmark(vm, args.runtime)
            except Exception:
                if vm.log.exists():
                    sys.stderr.write(vm.log.read_text(errors="replace")[-8000:])
                raise
            finally:
                vm.close()
            saves.append(save)
            resumes.append(resume)
            synced.append(flushed)
            allocated.append(kib)
        result.update(snapshot_us=saves, restore_us=resumes, synced_us=synced,
                      checkpoint_kib=allocated)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
