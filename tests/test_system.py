"""Whole Linux machines with their own init, root drive and live serial port."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import uuid

from bloodbox import AsyncSystem, ROOT, Snapshot, System, ToolError, Volume

ALPINE = ROOT/"build/systems/alpine.ext4"
UBUNTU = ROOT/"build/systems/ubuntu.ext4"


def name():
    return "os-" + uuid.uuid4().hex


def delete(item):
    if item in type(item).list():
        item.delete()


def cli(*args):
    return subprocess.check_output([ROOT/"bloodbox", *args], text=True)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


@unittest.skipUnless(ALPINE.is_file() and (ROOT/"build/vmlinux-system").is_file(), "make systems")
class WholeSystem(unittest.TestCase):
    def disk(self, path=ALPINE):
        item = Volume.import_raw(name(), path)
        self.addCleanup(delete, item)
        return item

    def result(self, vm, command):
        result = vm.shell(command, timeout_ms=20000)
        self.assertTrue(result["ok"], result)
        return result["stdout"]

    def boot(self, vm):
        out = vm.expect(b"bb# ", timeout_ms=30000)
        self.assertIn(b"BLOODBOX-CONSOLE", out)
        self.assertNotIn(b"Kernel panic", out)

    def test_power_cycle_preserves_named_snapshot_kernel_arguments(self):
        root, tag = self.disk(), name()
        marker = "bloodbox_test=" + name()
        with System(root, kernel=None, boot_args="quiet " + marker) as vm:
            self.boot(vm)
            before = self.result(vm, "cat /proc/cmdline")
            self.assertIn(marker, before)
            vm.snapshot(tag)
            checkpoint = next(s for s in vm.snapshots() if s.name == tag)
            self.addCleanup(delete, checkpoint)
        root.delete()
        # A new controller only knows the checkpoint name and disk geometry.
        with checkpoint.branch() as restored:
            self.assertEqual(self.result(restored, "cat /proc/cmdline"), before)
            self.assertEqual(restored.wait_halt("reboot\n").reason, "reset")
            restored.power_cycle()
            self.boot(restored)
            self.assertEqual(self.result(restored, "cat /proc/cmdline"), before)

    def test_generation_notifications(self):
        disk = self.disk()
        generations, random = set(), set()
        for kernel, cpus in ((None, 1), ("ubuntu", 4)):
            with self.subTest(kernel=kernel), System(disk, kernel=kernel, cpus=cpus) as vm:
                self.boot(vm)
                self.result(vm, "test -e /sys/bus/platform/drivers/vmgenid/BBX0001:00")
                boot_id = self.result(vm, "cat /proc/sys/kernel/random/boot_id")
                original = vm.info()["generation_id"]
                vm.pause()
                vm.resume()
                self.assertEqual(vm.info()["generation_id"], original)
                generations.add(original)

                def verify(guest):
                    generation = guest.info()["generation_id"]
                    self.assertRegex(generation, r"^[a-f0-9]{32}$")
                    self.assertNotIn(generation, generations)
                    generations.add(generation)
                    # The notification is an asynchronous threaded IRQ.
                    # Observe the guest driver's reseed, not just a changed ID.
                    result = self.result(guest, """
                        i=0
                        until dmesg | grep -q 'crng reseeded due to virtual machine fork'; do
                            i=$((i + 1))
                            test "$i" -lt 100 || exit 1
                            sleep 0.02
                        done
                        cat /proc/sys/kernel/random/boot_id /proc/sys/kernel/random/uuid
                    """)
                    self.assertEqual(result.splitlines()[0], boot_id.strip())
                    token = uuid.UUID(result.splitlines()[1])
                    self.assertNotIn(token, random)
                    random.add(token)
                    self.assertEqual(guest.info()["generation_id"], generation)

                vm.mark()
                for _ in range(3):
                    vm.rewind()
                    verify(vm)
                vm.unmark()
                # Save a fresh clean boot separately so the restored
                # message log cannot satisfy the acknowledgement test.
                vm.stop()
                vm.boot()
                self.boot(vm)
                boot_id = self.result(vm, "cat /proc/sys/kernel/random/boot_id")
                with vm.template() as seed:
                    for _ in range(2):
                        with seed.branch() as branch:
                            verify(branch)
                            branch.rewind()
                            verify(branch)
                snap = vm.begin_snapshot(name()).result()
                self.addCleanup(delete, snap)
                vm.restore(snap.name)
                verify(vm)
        self.assertEqual(len(random), 16)

    def test_import_export(self):
        disk = self.disk()
        with self.assertRaises(FileExistsError):
            Volume.import_raw(disk.name, ALPINE)
        with tempfile.TemporaryDirectory(dir=ROOT/"build") as root:
            exported = disk.export_raw(Path(root)/"out.raw")
            self.assertEqual(digest(exported), digest(ALPINE))
            self.assertEqual(exported.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                disk.export_raw(exported)
            link = Path(root)/"link"
            link.symlink_to(exported)
            with self.assertRaises(OSError):
                Volume.import_raw(name(), link)
            bad = Path(root)/"wrong.raw"
            bad.write_bytes(b"bad")
            with self.assertRaises(ValueError):
                Volume.import_raw(name(), bad)

    def test_alpine_init_shell_and_reboot(self):
        disk = self.disk()
        with System(disk, kernel=None) as vm:
            info = vm.info()
            self.assertEqual(info["volume"], disk.name)
            self.assertEqual(info["console"], "ttyS0")
            self.assertFalse(info["network"])
            self.boot(vm)
            self.assertEqual(self.result(vm, "cat /proc/1/comm; id -u; printf 'a b'"), "init\n0\na b")
            self.assertEqual(vm.shell("exit 72")["code"], 72)
            self.assertEqual(self.result(vm, "printf 'a\\nb'; echo \" 'c'\" >&2"), "a\nb 'c'\n")
            vm.expect(b"ENV-READY", data="export BB_VAR=vm; printf 'ENV-%s\\n' READY\n")
            self.assertEqual(self.result(vm, "echo $BB_VAR"), "vm\n")
            self.assertIn("no tool agent", vm.exec("true")["error"])
            with self.assertRaises(NotImplementedError):
                vm.put("a", "data")
            with self.assertRaises(NotImplementedError):
                vm.get("a")
            with self.assertRaises(ValueError):
                vm.template(warmup=":")
            vm.pause()
            with self.assertRaises(ToolError):
                vm.console()
            vm.resume()
            self.result(vm, "echo data > /root/result; sync")
            with vm.attempt():
                self.result(vm, "rm /root/result; sync")
            self.assertEqual(self.result(vm, "cat /root/result"), "data\n")
            out = vm.console("reboot -f\n", wait_ms=250)
            deadline = time.monotonic() + 10
            while out.running and time.monotonic() < deadline:
                out = vm.console(wait_ms=250)
            self.assertFalse(out.running)
            self.assertEqual(vm.info()["state"], "halted")
            self.assertEqual(vm.console("hello").accepted, 0)
            with self.assertRaises(EOFError):
                vm.expect("not here")
            other = vm.save_disk(name())
            self.addCleanup(delete, other)
            vm.stop()
            self.assertEqual(vm.info()["state"], "stopped")
            vm.boot()
            self.boot(vm)
            self.result(vm, "test ! -e /root/result")
        with System(other, kernel=None) as vm:
            self.boot(vm)
            self.assertEqual(self.result(vm, "cat /root/result"), "data\n")

    def test_com1_snapshot_during_transmit(self):
        # A long write yields to the scheduler before the host buffer fills.
        # Save while the emulated UART still owes Linux its next THRE edge.
        n = 16471
        disk = self.disk()
        for cpus in (1, 4):
            with self.subTest(cpus=cpus), System(disk, kernel=None, cpus=cpus) as vm:
                self.boot(vm)
                self.result(vm, "stty -echo")
                vm.expect(b"BEGIN", data=f"printf BEGIN; head -c {n} /dev/zero; printf COM1-END\n")
                part = vm.console(limit=8192, wait_ms=3000)
                self.assertGreater(len(part.data), 0)
                self.assertLess(len(part.data), 8192)
                self.assertEqual(part.data, bytes(len(part.data)))

                def finish(state):
                    tail = state.expect(b"COM1-END", timeout_ms=30000)
                    self.assertEqual(tail, bytes(n - len(part.data)) + b"COM1-END")
                    self.assertEqual(self.result(state, "printf awake"), "awake")

                vm.mark()
                finish(vm)
                vm.rewind()
                vm.unmark()
                with vm.template(storage="file") as seed, seed.branch() as branch:
                    finish(branch)
                finish(vm)

    def test_virtio_console_backpressure_and_restores(self):
        disk = self.disk()
        with self.assertRaises(ValueError):
            System(disk, console="invalid", kernel=None)
        # Stop just 97 bytes into a much larger write. Completion may be
        # waiting on an outstanding descriptor when the snapshot is taken.
        n = 131099
        marker, end = b"BB-START", b"BB-END"
        script = (f"printf BB-START; head -c {n} /dev/zero | tr '\\000' z; printf BB-END\n")
        for transport, cpus in (("auto", 4), ("pipe", 1)):
            with self.subTest(transport=transport), System(disk, kernel=None, cpus=cpus,
                                                          console="hvc0", transport=transport) as vm:
                self.boot(vm)
                self.assertEqual(self.result(vm, "stty -echo; tty").strip(), "/dev/hvc0")
                vm.expect(marker, data=script)
                part = vm.console(limit=97, wait_ms=2000)
                self.assertEqual(part.data, b"z"*97)
                def check(state):
                    self.assertEqual(state.info()["console"], "hvc0")
                    self.assertEqual(state.expect(end, timeout_ms=30000), b"z"*(n-97) + end)
                    self.assertEqual(self.result(state, "echo alive"), "alive\n")
                vm.mark()
                check(vm)
                vm.rewind()
                vm.unmark()
                with vm.template(storage="file") as template, template.branch() as child:
                    check(child)
                tag = name()
                vm.snapshot(tag)
                snapshot = next(s for s in vm.snapshots() if s.name == tag)
                self.addCleanup(delete, snapshot)
                check(vm)
            with snapshot.branch() as fork:
                check(fork)
                self.assertEqual(fork.wait_halt("reboot\n").reason, "reset")
                fork.power_cycle()
                self.boot(fork)
                self.assertEqual(self.result(fork, "tty").strip(), "/dev/hvc0")
        self.assertEqual(cli("system", "run", disk.name, "tty", "--fast",
                             "--console", "hvc0").strip(), "/dev/hvc0")

    def test_named_binary_port_backpressure_and_restores(self):
        disk = self.disk()
        with self.assertRaises(ValueError):
            System(disk, port="absent", kernel=None)
        with System(disk, kernel=None) as none:
            self.assertEqual(none.info()["serial_port"], "")
            with self.assertRaises(ToolError):
                none.port_io()
        # hvc0 also shows up in /dev/vport*. Select by the negotiated name.
        echo = ('for dev in /sys/class/virtio-ports/*; do '
                'if grep -Fqx org.bloodbox.port "$dev/name" 2>/dev/null; then '
                'exec 9<>"/dev/$(basename "$dev")"; printf A.HELLO.END >&9; '
                'cat <&9 >&9 & break; fi; done')
        wire = bytes(range(256)) * 1024
        for console, cpus, transport in (("ttyS0", 1, "pipe"), ("hvc0", 4, "auto")):
            with self.subTest(console=console), System(disk, kernel=None, cpus=cpus, port="raw",
                                                      transport=transport, console=console) as vm:
                self.boot(vm)
                self.assertFalse(vm.info()["port_connected"])
                self.assertEqual(vm.port_io(b"not queued", wait_ms=1).accepted, 0)
                self.result(vm, echo)
                for bad in (dict(data=b"x"*262145), dict(wait_ms=0), dict(limit=262145),
                            dict(until=b""), dict(until=b"x"*257), dict(more_input=1)):
                    with self.assertRaises(ValueError):
                        vm.port_io(**bad)
                for marker, expected in ((b".", b"A."), (b".", b"HELLO."), (b"END", b"END")):
                    result = vm.port_io(until=marker, wait_ms=2000)
                    self.assertEqual(result, (expected, 0, True, True, False))
                part = vm.port_io(wire, limit=97, wait_ms=2000)
                self.assertEqual(part.data, wire[:97])
                self.assertGreaterEqual(part.accepted, 97)
                self.assertTrue(part.connected and part.running)

                def check(state):
                    self.assertEqual(state.info()["serial_port"], "raw")
                    self.assertTrue(state.info()["port_connected"])
                    self.assertEqual(state.info()["console"], console)
                    tail = state.port_io(wire[part.accepted:], limit=len(wire)-97, wait_ms=5000)
                    self.assertEqual(part.accepted + tail.accepted, len(wire))
                    self.assertTrue(tail.data == wire[97:])
                    self.assertEqual(self.result(state, "printf separate"), "separate")
                    stream = wire[:-3] + b"finished" + wire + b"last"
                    # The first marker is split across the 256 KiB boundary.
                    self.assertTrue(state.port_expect("finished", data=stream[:262149]) == stream[:262149])
                    self.assertTrue(state.port_expect("last", data=stream[262149:]) == wire + b"last")

                vm.mark()
                check(vm)
                vm.rewind()
                vm.unmark()
                with vm.template(storage="file") as seed, seed.branch() as branch:
                    check(branch)
                tag = name()
                vm.snapshot(tag)
                snap = next(s for s in vm.snapshots() if s.name == tag)
                self.addCleanup(delete, snap)
                check(vm)
            with snap.branch() as other:
                check(other)
                other.power_cycle(force=True)
                self.boot(other)
                self.assertEqual(other.info()["serial_port"], "raw")
                self.assertFalse(other.info()["port_connected"])

    def test_virtio_console_binary_input(self):
        with System(self.disk(), kernel=None, console="hvc0", cpus=2) as vm:
            self.boot(vm)
            self.result(vm, "stty -echo")
            data = bytes(range(256))*257 + b"\x00\xff"
            command = (f"stty raw -echo; printf READY; head -c {len(data)} >/dev/shm/x; "
                       "cat /dev/shm/x; stty sane -echo; printf BBX-DONE\n")
            vm.expect("READY", data=command)
            reply = vm.expect("BBX-DONE", data=data, poll_ms=1, timeout_ms=20000)
            self.assertEqual(reply, data + b"BBX-DONE")
            self.assertEqual(self.result(vm, "wc -c </dev/shm/x").strip(), str(len(data)))

    @unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE"), "long COM1 transfer")
    def test_com1_sustained_short_poll_input(self):
        # A continuous FIFO refill used to stop at about 267,000 bytes
        # with interrupts still asserted. Require a complete guest digest.
        with System(self.disk(), kernel=None, cpus=1) as vm:
            self.boot(vm)
            self.result(vm, "stty -echo")
            data = bytes(range(256))*1153 + b"END"
            command = (f"stty raw -echo; printf READY; head -c {len(data)} | sha256sum; "
                       "stty sane -echo; printf BBX-DONE\n")
            vm.expect("READY", data=command)
            output = vm.expect("BBX-DONE", data=data, poll_ms=1, timeout_ms=120000)
            self.assertEqual(output.split()[0], hashlib.sha256(data).hexdigest().encode())
            self.assertEqual(self.result(vm, "echo alive"), "alive\n")

    def test_serial_marker_stops_before_next_write(self):
        disk = self.disk()
        for transport, cpus in (("pipe", 1), ("auto", 4)):
            with self.subTest(transport=transport), System(disk, kernel=None, cpus=cpus,
                                                          transport=transport) as vm:
                self.boot(vm)
                for bad in (b"", b"x" * 257, "é" * 129):
                    with self.assertRaises(ValueError):
                        vm.console(until=bad)
                self.assertFalse(vm.call("console", wait_ms=25, limit=1024, until_base64="!")["ok"])
                self.result(vm, "stty -echo")
                marker = b"AA\x00\xffZ"
                part = vm.console("printf 'AAA\\000\\377Z'; printf 'FOLLOWING\\n'\n",
                                  wait_ms=2000, until=marker)
                self.assertTrue(part.data.endswith(marker), part)
                self.assertNotIn(b"FOLLOWING", part.data)
                # The last outb must be completed exactly once on save.
                with vm.template(storage="file") as seed, seed.branch() as later:
                    for guest in (vm, later):
                        after = guest.expect(b"FOLLOWING", poll_ms=1000)
                        self.assertEqual(after, b"FOLLOWING")
                        self.assertEqual(self.result(guest, "printf live"), "live")

    def test_serial_long_and_split_markers(self):
        with System(self.disk(), kernel=None) as vm:
            self.boot(vm)
            self.result(vm, "stty -echo")
            # Start at a known byte and force an overlapping wakeup marker
            # to straddle the UART's 8192-byte per-slice backpressure limit.
            tag = b"a"*300 + b"ababc"
            command = ("printf 'BEGIN'; head -c 8190 /dev/zero | tr '\\000' a; "
                       "printf 'ababc'; printf 'TAIL'\n")
            vm.expect(b"BEGIN", data=command)
            output = vm.expect(tag, timeout_ms=20000, poll_ms=2000)
            self.assertEqual(output, b"a"*8190 + b"ababc")
            self.assertEqual(vm.expect("TAIL"), b"TAIL")

    def test_serial_flow_and_snapshot(self):
        disk = self.disk()
        snap = Snapshot("system", name(), 128, volume=disk.name, system=True)
        self.addCleanup(delete, snap)
        with System(disk, kernel=None, transport="pipe") as vm:
            self.boot(vm)
            for args in ({"wait_ms": 0}, {"data": b"a" * 4097}, {"limit": 16385}):
                with self.assertRaises(ValueError):
                    vm.console(**args)
            with self.assertRaises(TimeoutError):
                vm.expect("no-marker", timeout_ms=20)
            # Pause in the middle of an outbound serial stream and preserve
            # pending output and partially executed instructions.
            start = b"BB-START"
            end = b"BB-DONE"
            cmd = b"printf 'BB-%s' START; head -c 31000 /dev/zero | tr '\\000' z; printf 'BB-%s' DONE\n"
            r = vm.console(cmd, limit=127, wait_ms=200)
            self.assertEqual(r.accepted, len(cmd))
            prefix = bytearray(r.data)
            while start not in prefix or prefix.count(b'z') < 100:
                r = vm.console(limit=311, wait_ms=100)
                self.assertTrue(r.running)
                self.assertLessEqual(len(r.data), 311)
                prefix.extend(r.data)
                self.assertLess(len(prefix), 2000)
            vm.park(snap.name)
            self.assertEqual(vm.info()["state"], "stopped")
            vm.restore(snap.name)
            tail = vm.expect(end, timeout_ms=20000).partition(end)[0]
            self.assertEqual(prefix.partition(start)[2] + tail, b"z"*31000)
        disk.delete()
        with snap.branch() as vm:
            self.assertEqual(vm.expect(end, timeout_ms=20000).partition(end)[0], tail)
            self.assertEqual(self.result(vm, "echo recovered"), "recovered\n")

    def test_power_cycle_guards_and_halted_snapshot(self):
        disk = self.disk()
        with System(disk, kernel=None) as vm:
            self.boot(vm)
            with self.assertRaises(TypeError):
                vm.power_cycle(force="false")
            with self.assertRaises(ToolError):
                vm.power_cycle()
            with self.assertRaises(TimeoutError):
                vm.wait_halt(timeout_ms=20)
            vm.pause()
            with self.assertRaises(ToolError):
                vm.power_cycle(force=True)
            vm.resume()
            vm.mark()
            with self.assertRaises(ToolError):
                vm.power_cycle(force=True)
            self.result(vm, "printf ok >file; sync")
            stop = vm.wait_halt("poweroff\n")
            self.assertEqual((stop.accepted, stop.reason), (9, "poweroff"))
            self.assertIn(b"Power down", stop.data)
            self.assertEqual(vm.info()["halt_reason"], "poweroff")
            self.assertEqual(vm.wait_halt("ignored\n").accepted, 0)
            checkpoint = name()
            vm.snapshot(checkpoint)
            try:
                vm.rewind()
                vm.unmark()
                self.assertNotIn("halt_reason", vm.info())
                self.result(vm, "test ! -e file")
                vm.restore(checkpoint)
                self.assertEqual(vm.info()["halt_reason"], "poweroff")
            finally:
                vm.delete(checkpoint)
            vm.power_cycle()
            self.boot(vm)
            self.assertEqual(self.result(vm, "cat file"), "ok")
            vm.power_cycle(force=True)
            self.boot(vm)
            self.assertEqual(self.result(vm, "cat file"), "ok")

    def test_power_cycle_retains_all_private_drives(self):
        for mode in ("file", "memory"):
            root = self.disk()
            drives = [Volume.create(name(), size_mib=32) for _ in range(3)]
            for drive in drives:
                self.addCleanup(delete, drive)
            opts = dict(kernel=None, memory=192, cpus=4, drives=drives, disk_mode=mode)
            mount = "set -e; for d in b c d; do mkdir -p /mnt/$d; mount /dev/vd$d /mnt/$d; done"
            check = "set -e; for d in b c d; do test \"$(cat /mnt/$d/drive)\" = \"$d\"; done; cat /root/item"
            with self.subTest(mode=mode), System(root, **opts) as source:
                self.boot(source)
                self.result(source, mount)
                self.result(source, "for d in b c d; do echo $d >/mnt/$d/drive; done; echo source >item; sync")
                with source.template() as seed, seed.branch() as vm:
                    for d in [root, *drives]:
                        d.delete()
                    self.assertEqual(self.result(vm, check), "source\n")
                    self.result(vm, "echo child >item; echo retained >/mnt/d/other")
                    for i in range(2):
                        before = vm.info()
                        first = vm.metrics()["instance"]
                        self.assertEqual(vm.wait_halt("reboot\n").reason, "reset")
                        vm.power_cycle()
                        self.boot(vm)
                        self.assertGreater(vm.metrics()["instance"], first)
                        after = vm.info()
                        self.assertNotEqual(before["generation_id"], after["generation_id"])
                        self.assertEqual(after["drive_sizes_mib"], [128, 32, 32, 32])
                        self.assertEqual(after["private_disk"], before["private_disk"])
                        self.result(vm, mount)
                        self.assertEqual(self.result(vm, check + "; cat /mnt/d/other"), "child\nretained\n")
                        current = len(os.listdir(f"/proc/{vm.process.pid}/fd"))
                        if i:
                            self.assertEqual(previous, current)
                        previous = current
                    vm.mark()
                    self.result(vm, "echo new >item; rm /mnt/c/drive; sync")
                    vm.rewind()
                    vm.unmark()
                    self.assertEqual(self.result(vm, check), "child\n")
                    checkpoint = name()
                    vm.snapshot(checkpoint)
                    try:
                        with System(root, snapshot=checkpoint, **opts) as other:
                            self.assertEqual(self.result(other, check + "; cat /mnt/d/other"), "child\nretained\n")
                    finally:
                        vm.delete(checkpoint)
                    self.result(vm, "sync")
                    data = vm.save_disk(name(), index=3)
                    self.addCleanup(delete, data)
                    with System(self.disk(), kernel=None, drives=[data]) as readback:
                        self.boot(readback)
                        self.assertEqual(self.result(readback, "mount /dev/vdb /mnt && cat /mnt/drive /mnt/other"),
                                         "d\nretained\n")
                self.assertEqual(self.result(source, check + "; test ! -e /mnt/d/other"), "source\n")

    @unittest.skipUnless(UBUNTU.is_file(), "make systems")
    def test_clean_guest_poweroff_and_offline_fsck(self):
        samples = []
        for image, kernel, command in ((ALPINE, None, "poweroff"), (UBUNTU, "ubuntu", "systemctl poweroff")):
            with System(self.disk(image), kernel=kernel, cpus=2) as vm:
                self.boot(vm)
                self.result(vm, "printf persistent >/root/checkout")
                halted = vm.wait_halt(command + "\n", timeout_ms=30000)
                self.assertEqual(halted.reason, "poweroff")
                self.assertNotIn(b"I/O error", halted.data)
                sample = vm.save_disk(name())
                self.addCleanup(delete, sample)
                samples.append(sample)
        with System(self.disk(UBUNTU), cpus=2, drives=samples) as reader:
            self.boot(reader)
            for d in "bc":
                verified = self.result(reader, f"e2fsck -fn /dev/vd{d}")
                self.assertIn("Pass 5", verified)
                self.assertNotIn("journal recovery", verified)
                self.assertEqual(self.result(reader, f"mount -o ro,noload /dev/vd{d} /mnt && "
                                             "cat /mnt/root/checkout && umount /mnt"), "persistent")

    def test_cli_and_async(self):
        disk = Volume(name())
        self.addCleanup(delete, disk)
        self.assertEqual(json.loads(cli("volume", "import", disk.name, ALPINE))["name"], disk.name)
        snap = Snapshot("system", name(), 128, volume=disk.name, system=True)
        self.addCleanup(delete, snap)
        self.assertEqual(cli("system", "run", disk.name, "echo staged >result; cat result",
                             "--fast", "--save", snap.name), "staged\n")
        self.assertEqual(cli("snapshot", "run", "system", snap.name, "cat result"), "staged\n")
        self.assertTrue(json.loads(cli("snapshot", "verify", "system", snap.name))["verified"])
        self.assertEqual(cli("system", "run", disk.name, "cat result", "--fast",
                             "--snapshot", snap.name), "staged\n")

        async def run():
            async with AsyncSystem(disk, kernel=None, snapshot=snap.name) as src:
                async with await src.template() as seed:
                    async def operate(vm, value):
                        self.assertIsInstance(vm, AsyncSystem)
                        await vm.shell(f"echo {value} >result; sync")
                        return (await vm.shell("cat result"))["stdout"]
                    self.assertEqual(await seed.map([3, 5], operate, concurrency=2), ["3\n", "5\n"])
                self.assertEqual((await src.shell("cat result"))["stdout"], "staged\n")
                self.assertEqual((await src.wait_halt("reboot\n")).reason, "reset")
                await src.power_cycle()
                await src.expect("bb# ", timeout_ms=30000)
                self.assertEqual((await src.shell("cat result"))["stdout"], "staged\n")
        asyncio.run(run())

    def test_cli_shutdown_export(self):
        source = self.disk()
        saved = Volume(name())
        self.addCleanup(delete, saved)
        cli("system", "run", source.name, "echo powered >note", "--fast",
            "--poweroff", "--save-disk", saved.name)
        self.assertEqual(cli("system", "run", saved.name, "cat note", "--fast"), "powered\n")
        self.assertEqual(cli("system", "run", source.name, "test ! -e note", "--fast"), "")

    @unittest.skipUnless(UBUNTU.is_file(), "make systems")
    def test_ubuntu_live_systemd(self):
        disk = self.disk(UBUNTU)
        with System(disk, cpus=4) as vm:
            self.boot(vm)
            self.assertEqual(self.result(vm, "cat /proc/1/comm; nproc; systemctl is-system-running --wait"),
                             "systemd\n4\nrunning\n")
            self.result(vm, "systemctl is-active --quiet bloodbox-generation.service && "
                            "test -e /sys/bus/platform/drivers/vmgenid/BBX0001:00")
            self.assertEqual(self.result(vm, "dpkg --audit; dpkg-query -W systemd").split(),
                             ["systemd", "259.9-0ubuntu0.1"])
            self.result(vm, "systemd-run --quiet --unit=hold --service-type=exec /bin/sleep 600")
            identity = ("systemctl is-active hold; systemctl show -p MainPID --value hold; "
                        "cat /proc/sys/kernel/random/boot_id; cat /root/state")
            self.result(vm, "echo before >/root/state; sync")
            before = self.result(vm, identity)
            self.assertTrue(before.startswith("active\n"), before)
            self.assertGreater(int(before.splitlines()[1]), 1)
            self.assertTrue(before.endswith("before\n"))
            vm.mark()
            self.result(vm, "systemctl stop hold; echo after >/root/state; sync")
            vm.rewind()
            vm.unmark()
            self.assertEqual(self.result(vm, identity), before)
            snap = vm.begin_snapshot(name()).result()
            self.addCleanup(delete, snap)
            self.assertTrue(snap.system)
            self.assertIn(snap, vm.snapshots())
            with vm.template() as seed:
                def exercise(index):
                    with seed.branch() as branch:
                        self.assertEqual(self.result(branch, identity), before)
                        self.result(branch, f"systemctl stop hold && echo {index} >/root/state && sync")
                        self.assertEqual(self.result(branch, "cat /root/state"), f"{index}\n")
                        branch.rewind()
                        self.assertEqual(self.result(branch, identity), before)
                with ThreadPoolExecutor(2) as pool:
                    list(pool.map(exercise, range(2)))
            self.assertEqual(self.result(vm, identity), before)
        disk.delete()
        with snap.branch() as vm:
            self.assertEqual(self.result(vm, identity), before)
            self.assertEqual(self.result(vm, "systemd-run --quiet --pipe --wait /bin/sh -c 'echo ok'"), "ok\n")
