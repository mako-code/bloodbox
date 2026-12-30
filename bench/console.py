#!/usr/bin/env python3
"""Compare COM1, Virtio console and raw Virtio serial I/O in matching Linux guests."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import random
import time

from measure import Run, ROOT, require, cpu_clock
from power import fixture
from bloodbox import System


class Trial(System):
    calls = 0
    raw_port = False

    def console(self, *args, **kwargs):
        self.calls += 1
        return super().console(*args, **kwargs)

    def port_io(self, *args, **kwargs):
        self.calls += 1
        return super().port_io(*args, **kwargs)

    def exchange(self, *args, **kwargs):
        return (self.port_expect if self.raw_port else self.expect)(*args, **kwargs)

    def start_port(self):
        # A noninteractive shell reads commands over a character device.
        # No termios, prompts or escape processing on this channel.
        cmd = ('for dev in /sys/class/virtio-ports/*; do '
               'if grep -Fqx org.bloodbox.port "$dev/name" 2>/dev/null; then '
               'exec 9<>"/dev/$(basename "$dev")"; /bin/sh <&9 >&9 2>&9 & break; fi; done')
        require(self.shell(cmd)["ok"] and self.info()["port_connected"], "raw shell missing")
        self.raw_port = True


def request(guest, cpu, seq):
    # The marker is computed by the shell. Echo alone cannot pass.
    cmd = f"printf 'R%08d=%d=END' {seq} $(({seq}+3))\n"
    marker = f"R{seq:08d}={seq+3}=END".encode()
    calls = guest.calls
    used = cpu()
    start = time.perf_counter_ns()
    reply = guest.exchange(marker, data=cmd, timeout_ms=15000, poll_ms=100)
    wall = (time.perf_counter_ns() - start) / 1000
    elapsed = (cpu() - used) / 1000
    require(reply.count(marker) == 1, reply[-128:])
    return dict(seq=seq, reply_us=wall, host_cpu_us=elapsed, calls=guest.calls-calls)


def binary(guest, cpu, payload, escape_sysrq):
    token = sha256(payload).hexdigest()
    header = f"READY-{token[:16]}"
    middle = f"GOT-{token[16:32]}"
    end = f"END-{token[32:48]}"
    # Pause the guest at a marker before each leg. The upload time includes
    # writing a tmpfs file and calculating its digest. The read uses cat.
    raw, sane = ("", "") if guest.raw_port else ("stty raw -echo; ", "stty sane -echo; ")
    cmd = (f"{raw}printf {header}; head -c {len(payload)} >/dev/shm/bb-test; "
           f"sha256sum /dev/shm/bb-test; printf {middle}; cat /dev/shm/bb-test; "
           f"rm -f /dev/shm/bb-test; {sane}printf {end}\n")
    # The Ubuntu kernel enables CONFIG_MAGIC_SYSRQ. Linux hvc interprets
    # Ctrl-O as a prefix even in raw termios mode. Doubling a literal Ctrl-O
    # delivers one byte. Keep the compact and COM1 paths transparent.
    wire = payload.replace(b"\x0f", b"\x0f\x0f") if escape_sysrq else payload
    guest.exchange(header, data=cmd, timeout_ms=30000)
    calls = guest.calls
    used = cpu()
    start = time.perf_counter_ns()
    received = guest.exchange(middle, data=wire, poll_ms=1, timeout_ms=600000)
    finish = time.perf_counter_ns()
    guest_cpu = cpu()
    send_calls = guest.calls - calls
    require(received.split()[0] == token.encode(), ("guest digest", received[:100]))
    copied = guest.exchange(end, timeout_ms=600000, max_bytes=len(payload)+4096, poll_ms=100)
    elapsed = time.perf_counter_ns() - finish
    read_cpu = cpu() - guest_cpu
    expected = payload + end.encode()
    if copied != expected:
        at = next((i for i, (x, y) in enumerate(zip(copied, expected)) if x != y),
                  min(len(copied), len(expected)))
        extra = len(copied) - len(expected)
        # A kernel warning can be interleaved even on a raw tty. Retain
        # its position and a bounded prefix. Never filter it to pass.
        inserted = extra > 0 and copied[at+extra:] == expected[at:]
        raise RuntimeError(("guest bytes", at, len(copied), extra, "insertion", inserted,
                            copied[at:at+160], "expected", expected[at:at+32]))
    return dict(sha256=token, upload_bytes=len(wire), upload_calls=send_calls, download_calls=guest.calls-calls-send_calls,
                upload_us=(finish-start)/1000, download_us=elapsed/1000,
                upload_cpu_us=(guest_cpu-used)/1000, download_cpu_us=read_cpu/1000,
                upload_mib_per_s=len(payload)*1e9/((1 << 20)*(finish-start)),
                download_mib_per_s=len(payload)*1e9/((1 << 20)*elapsed))


def pair(run, image, cpus, args):
    print("Paired consoles", image, cpus, flush=True)
    stats, streams, sessions = {}, {}, {}
    with ExitStack() as stack:
        disk = fixture(stack, image)
        for tty in args.consoles:
            device = "hvc0" if tty == "raw" else tty
            guest = stack.enter_context(Trial(disk, memory=768 if image == "ubuntu" else 128,
                                              cpus=cpus, console=device, port="raw" if tty == "raw" else None,
                                              kernel="ubuntu" if image == "ubuntu" else None))
            guest.expect("bb# ", timeout_ms=90000)
            require(guest.info()["console"] == device, "mismatched console")
            result = guest.shell("stty -echo && tty")
            require(result["ok"] and result["stdout"].strip() == "/dev/" + device, result)
            if tty == "raw":
                guest.start_port()
            sessions[tty] = guest, cpu_clock(guest.process.pid)
            stats[tty], streams[tty] = [], []
        for i in range(-2, args.rounds):
            for tty in args.consoles[::(-1 if i % 2 else 1)]:
                sample = request(*sessions[tty], i + 2)
                if i >= 0:
                    stats[tty].append(sample)
        for i in range(args.streams):
            payload = random.Random(1271+i).randbytes(args.bytes)
            for tty in args.consoles[::(-1 if i % 2 else 1)]:
                sample = binary(*sessions[tty], payload, tty == "hvc0" and image == "ubuntu")
                streams[tty].append(sample)
                print(tty, i, *(round(sample[k + "_mib_per_s"], 2) for k in ("upload", "download")),
                      "MiB/s", flush=True)
        for tty, (guest, _) in sessions.items():
            logs = guest.shell("messages=$(dmesg) || exit 1; "
                               "printf '%s\\n' \"$messages\" | grep -Ei "
                               "'soft lockup|hard lockup|kernel panic|rcu: .*stall'; test $? = 1")
            require(logs["ok"] and not logs["stdout"], ("kernel diagnostics", logs))
            stop = "systemctl poweroff\n" if image == "ubuntu" else "poweroff\n"
            require(guest.wait_halt(stop, timeout_ms=90000).reason == "poweroff", "failed poweroff")
            run.record("console", stats[tty], image=image, cpus=cpus, console=tty)
            run.record("console-binary", streams[tty], image=image, cpus=cpus, console=tty, bytes=args.bytes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=64)
    parser.add_argument("--streams", type=int, default=3)
    parser.add_argument("--bytes", type=int, default=1 << 20)
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--images", nargs="+", choices=("alpine", "ubuntu"), default=["alpine", "ubuntu"])
    parser.add_argument("--consoles", nargs="+", choices=("ttyS0", "hvc0", "raw"), default=["ttyS0", "hvc0", "raw"])
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/console.json")
    args = parser.parse_args()
    if (args.rounds < 1 or args.streams < 1 or not 1 <= args.bytes <= 16 << 20
            or not all(1 <= i <= 32 for i in args.cpus) or len(set(args.consoles)) != len(args.consoles)):
        parser.error("use positive rounds and streams, up to 16 MiB, distinct consoles and 1–32 CPUs")
    report = Run(args.output, ["../bench/console.py", "../sdk/serial.py", "../bloodbox.py",
                              "vmlinux-system", "kernels/ubuntu/vmlinuz",
                              *["systems/" + name + ".ext4" for name in args.images]], __doc__)
    for image in args.images:
        for cpus in args.cpus:
            pair(report, image, cpus, args)
    report.finish()


if __name__ == "__main__":
    main()
