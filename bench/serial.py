#!/usr/bin/env python3
"""Pair COM1 polling and early marker detection in the same live Linux shell."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time

from measure import Run, ROOT, require, cpu_clock
from power import fixture
from bloodbox import System


class Trial(System):
    detect = True

    def console(self, *args, **kwargs):
        self.calls += 1
        if not self.detect:
            # Same VMM, shell, input, and deadline. Wait for the slice
            # boundary or a full buffer, as in the original protocol.
            kwargs.pop("until", None)
        return super().console(*args, **kwargs)


def measure(report, distro, cpus, polls, rounds):
    print("Serial", distro, cpus, flush=True)
    with ExitStack() as cleanup:
        disk = fixture(cleanup, distro)
        with Trial(disk, memory=768 if distro == "ubuntu" else 128, cpus=cpus,
                   kernel="ubuntu" if distro == "ubuntu" else None) as guest:
            guest.calls = 0
            guest.expect("bb# ", timeout_ms=90000)
            require(guest.shell("stty -echo")["ok"], "console setup")
            cpu = cpu_clock(guest.process.pid)
            sequence = 0
            for poll_ms in polls:
                observations = {True: [], False: []}
                for pair in range(-1, rounds):
                    for detect in ((False, True) if pair % 2 else (True, False)):
                        sequence += 1
                        # Require both a correct response and an exact
                        # sequence number. The command text has no marker.
                        command = f"printf 'R%08d=%d=END' {sequence} $(({sequence}+3))\n"
                        marker = f"R{sequence:08d}={sequence+3}=END".encode()
                        guest.detect = detect
                        guest.calls = 0
                        start_cpu = cpu()
                        start = time.perf_counter_ns()
                        response = guest.expect(marker, data=command, poll_ms=poll_ms, timeout_ms=15000)
                        wall = (time.perf_counter_ns() - start)/1000
                        consumed = (cpu() - start_cpu)/1000
                        require(response.count(marker) == 1, response[-128:])
                        if pair >= 0:
                            observations[detect].append(dict(pair=pair, reply_us=wall,
                                                          host_cpu_us=consumed, calls=guest.calls))
                for detect, rows in observations.items():
                    report.record("serial", rows, image=distro, cpus=cpus, poll_ms=poll_ms,
                                  mode="marker" if detect else "poll")
            halt = guest.wait_halt("systemctl poweroff\n" if distro == "ubuntu" else "poweroff\n")
            require(halt.reason == "poweroff", halt.reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=32)
    parser.add_argument("--cpus", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--images", nargs="+", choices=("alpine", "ubuntu"), default=["alpine","ubuntu"])
    parser.add_argument("--poll-ms", type=int, nargs="+", default=[25, 100])
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/serial.json")
    args = parser.parse_args()
    if (args.rounds < 1 or any(n < 1 or n > 32 for n in args.cpus)
            or any(t < 1 or t > 1000 for t in args.poll_ms)):
        parser.error("use positive rounds, 1–32 CPUs and 1–1000 ms poll intervals")
    report = Run(args.output, ["../bench/serial.py", "../sdk/serial.py", "../bloodbox.py",
                              "vmlinux-system", "kernels/ubuntu/vmlinuz",
                              *["systems/" + name + ".ext4" for name in args.images]], __doc__)
    for image in args.images:
        for cpus in args.cpus:
            measure(report, image, cpus, args.poll_ms, args.rounds)
    report.finish()


if __name__ == "__main__":
    main()
