"""Guest time at real KVM boundaries, including live TSC deadline timers."""
import os
import struct
import time
import unittest
import uuid

from bloodbox import Box, ROOT, Snapshot
from bench.cpu_state import response


KERNELS = [None] + (["ubuntu"] if (ROOT / "build/kernels/ubuntu/initrd").is_file() else [])


def install(vm):
    vm.put("probe", (ROOT / "build/guest-state").read_bytes())
    vm.checked("exec", cmd="chmod 700 probe")


def clocks(vm):
    out = vm.checked("exec", argv=["./probe", "--clock"])["stdout"]
    wall, mono, raw, ticks = map(int, out.split())
    return wall, mono, raw, ticks


def skew(vm):
    """Check kvmclock against the independently saved TSC of each core.

    The guest may select TSC as its own clocksource, so two guest time
    readings alone could agree even with the KVM paravirtual clock wrong.
    Layout is private to the BLOOD006 Linux x86-64 format.
    """
    with vm.template() as seed:
        f = seed._file.fileno()
        header = os.pread(f, 256, 0)
        if header[:8] != b"BLOOD006":
            raise ValueError("update the clock probe for the new format")
        khz, _, count, _, kvm_ns = struct.unpack_from("<4IQ", header, 224)
        if count != vm.cpus or khz == 0:
            raise ValueError("invalid CPU header")
        values = []
        for core in range(count):
            base = 2256 + core * 18768 + 2072 + 8
            index, ticks = struct.unpack("<I4xQ", os.pread(f, 16, base))
            if index != 0x10:
                raise ValueError("expected IA32_TSC")
            values.append(ticks * 1000000 // khz - kvm_ns)
        return values


@unittest.skipUnless((ROOT / "build/guest-state").is_file(), "make build/guest-state")
class Clocks(unittest.TestCase):
    def test_idle_active_and_wall(self):
        with self.assertRaises(ValueError):
            Box(clock="bogus")
        for kernel in KERNELS:
            for policy in ("active", "wall"):
                with self.subTest(kernel=kernel, clock=policy), Box(kernel=kernel, clock=policy) as vm:
                    install(vm)
                    self.assertEqual(vm.info()["clock"], policy)
                    times = clocks(vm)
                    prior = vm.info()["suspended_us"]
                    vm.pause()
                    begin = time.monotonic_ns()
                    time.sleep(.25)
                    end = time.monotonic_ns()
                    vm.resume()
                    now = clocks(vm)
                    budget = time.monotonic_ns() - end + 50_000_000
                    gap = end - begin
                    lost = (vm.info()["suspended_us"] - prior) * 1000
                    self.assertGreaterEqual(now[0] - times[0], gap - 20_000_000)
                    self.assertLess(abs(now[0] - time.time_ns()), budget)
                    self.assertTrue(all(b > a for a, b in zip(times, now)))
                    for i in (1, 2):
                        if policy == "active":
                            self.assertLess(now[i] - times[i], budget)
                            self.assertGreater(lost, gap - 1_000_000)
                        else:
                            self.assertGreaterEqual(now[i] - times[i], gap - 20_000_000)
                            self.assertEqual(lost, 0)
                    with vm.template() as seed, seed.branch() as child:
                        self.assertEqual(child.info()["clock"], policy)
                        self.assertGreater(clocks(child)[1], now[1])

    @unittest.skipUnless((ROOT / "build/vmlinux-smp").is_file(), "make smp")
    def test_rapid_rewinds_have_bounded_clock_skew(self):
        for kernel in KERNELS:
            with self.subTest(kernel=kernel), Box(kernel=kernel, cpus=4, memory=384 if kernel else 128) as vm:
                vm.checked("exec", cmd="true")
                vm.mark()
                samples = [skew(vm)]
                for _ in range(10):
                    vm.advance(1)
                    vm.rewind()
                    samples.append(skew(vm))
                for core in zip(*samples):
                    self.assertLess(max(core) - min(core), 10_000_000, samples)
                for sample in samples:
                    self.assertLess(max(sample) - min(sample), 1_000_000, samples)

    @unittest.skipUnless((ROOT / "build/vmlinux-smp").is_file(), "make smp")
    def test_busy_resume_and_capture_after_idle(self):
        for kernel in KERNELS:
            m = 384 if kernel else 128
            with self.subTest(kernel=kernel), Box(kernel=kernel, cpus=4, memory=m) as vm:
                install(vm)
                with vm.popen(["./probe", "4", "2"]) as p:
                    bits = response(p, b"", 1, 4, 8)["vector_bits"]
                    time.sleep(.7)
                    vm.mark()
                    name = "busy-" + uuid.uuid4().hex
                    vm.snapshot(name)
                    try:
                        # During the idle gap, all vCPUs were busy and
                        # Linux had multiple runnable tasks on every CPU.
                        # Charging 700 ms to them could trip the watchdog.
                        vm.advance(1)
                        response(p, b"n", 2, 4, 8, bits)
                        vm.rewind()
                        time.sleep(.65)
                        response(p, b"q", 1, 4, 8, bits)
                        snap = Snapshot("alpine", name, m, 4, kernel=kernel)
                        with snap.branch(clock="active") as child, child.attach_process(p.id) as other:
                            response(other, b"q", 1, 4, 8, bits)
                    finally:
                        vm.delete(name)

    def test_relative_timers_remain_armed(self):
        for kernel in KERNELS:
            with self.subTest(kernel=kernel), Box(kernel=kernel) as vm, vm.popen(
                    "printf ready; sleep 0.4; printf complete") as p:
                self.assertEqual(p.io(wait_ms=1000, limit=5).stdout, b"ready")
                time.sleep(.55)
                vm.mark()
                for step in range(2):
                    if step:
                        vm.rewind()
                    part = p.io(wait_ms=10)
                    self.assertTrue(part.running, part)
                    self.assertEqual(part.stdout, b"")
                    vm.advance(450)
                    end = p.communicate()
                    self.assertEqual((end.code, end.stdout), (0, b"complete"))
