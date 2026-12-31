"""Every rolling checkpoint must contain exactly what a full save would write."""
import hashlib
import os
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Box, ROOT, Snapshot, ToolError, Volume


def key():
    return "inc-" + uuid.uuid4().hex


def path(item):
    return ROOT / "state" / item.filename


def payload(item):
    # KVM clock readings and optional page hints in BLOOD006 are sampled
    # for each save. Hash all RAM, including holes, and all embedded disks.
    with path(item).open("rb") as f:
        if f.read(8) != b"BLOOD006":
            raise ValueError("update the offset for this checkpoint format")
        f.seek(262144)
        return hashlib.file_digest(f, "sha256").digest()


def remove(item):
    if path(item).exists():
        item.delete()


class CheckpointTimings(unittest.TestCase):
    def test_benchmark_times_two_first_saves(self):
        from bench import run

        # Use real saves and restores but a deterministic benchmark clock.
        saves = []

        class TimedBox(Box):
            def snapshot(self, name, **options):
                reply = super().snapshot(name, **options)
                saves.append((self, options.get("durable")))
                clock.perf_counter_ns.return_value += 3000 if reply["durable"] else 5000
                return reply

        with patch.object(run, "Box", TimedBox), patch.object(run, "time") as clock:
            clock.perf_counter_ns.return_value = 0
            row = run.bloodbox("alpine", 1, 1)
        # The default first save and its incremental child precede the unsynced trial.
        self.assertEqual([mode for _, mode in saves], [None, None, False])
        self.assertIsNot(saves[0][0], saves[2][0])
        self.assertEqual(row["checkpoint_timing"], "separate")
        self.assertEqual(row["snapshot_us"], [5])
        self.assertEqual(row["synced_us"], [3])
        self.assertEqual(row["incremental_us"], [3])


class RollingSnapshots(unittest.TestCase):
    def test_inherit_explicit_plan_without_replaying_warmup(self):
        def hints(item):
            with path(item).open("rb") as f:
                f.seek(262144 - 32768)
                return f.read(32768)

        with Box() as vm:
            vm.write("token", "start")
            anchor, next_save, plain = [self.item(vm) for _ in range(3)]
            vm.snapshot(anchor.name, warmup="test ! -e once && touch once && rm token",
                        track_changes=True)
            plan = hints(anchor)
            self.assertTrue(0 < int.from_bytes(plan[:4], "little") < 8192)
            vm.write("once", "prevent a second warmup")
            vm.write("token", "changed")
            job = vm.begin_snapshot(next_save.name, track_changes=True)
            job.result(30)
            if vm.info()["prefetch"] and job.snapshot_method in ("tracked", "previous"):
                self.assertEqual(hints(next_save), plan)
            anchor.delete()
            vm.snapshot(plain.name, incremental=False)
            self.assertNotEqual(hints(plain), plan)
            self.assertEqual(payload(plain), payload(next_save))
        with next_save.branch() as child:
            self.assertEqual(child.read("token"), "changed")
            self.assertEqual(child.read("once"), "prevent a second warmup")
            desc = self.item(child)
            if child.snapshot(desc.name)["snapshot_method"] == "backing" and child.info()["hint_pages"]:
                self.assertEqual(hints(desc), plan)
        with Box(snapshot=next_save.name, observe=False) as direct:
            clean = self.item(direct)
            direct.snapshot(clean.name)
            self.assertEqual(hints(clean), bytes(32768))

    def item(self, vm):
        s = Snapshot(vm.image, key(), vm.memory, vm.cpus, vm.workspace, vm.volume,
                     vm.docker, vm.kernel, vm.system, vm.link_side, vm.drives)
        self.addCleanup(remove, s)
        return s

    def compare(self, vm):
        delta, full = self.item(vm), self.item(vm)
        d = vm.snapshot(delta.name)
        f = vm.snapshot(full.name, incremental=False)
        self.assertTrue(d["durable"] and f["durable"])
        self.assertEqual(f["snapshot_method"], "full")
        self.assertFalse(f["reflink"])
        self.assertEqual(payload(delta), payload(full))
        if d["reflink"]:
            # Two full saves can differ by the zero pages the host holds.
            self.assertLessEqual(d["ram_written_bytes"], f["ram_written_bytes"])
        self.assertGreater(f["ram_written_bytes"], 0)
        self.assertEqual(d["reflink"], d["snapshot_method"] != "full")
        # A third save without executing any guest code should not write
        # even one RAM page on filesystems supporting range cloning.
        pending = vm.begin_snapshot(self.item(vm).name)
        if pending.snapshot_method == "previous":
            self.assertEqual(pending.ram_written_bytes, 0)
        last = pending.result(30)
        self.assertEqual(payload(last), payload(full))
        full.delete()
        last.delete()
        return delta

    def test_churn_reclaim_and_undo(self):
        for kernel in [None] + (["ubuntu"] if (ROOT / "build/kernels/ubuntu/initrd").exists() else []):
            with self.subTest(kernel=kernel), Box(memory=385 if kernel else 161, kernel=kernel) as vm:
                vm.write("token", "keep")
                vm.checked("exec", cmd="dd if=/dev/urandom of=large bs=1M count=33")
                first = self.item(vm)
                vm.snapshot(first.name)
                vm.checked("exec", cmd="rm large")
                if not kernel:
                    vm.trim()
                vm.mark()
                vm.checked("exec", cmd="dd if=/dev/urandom of=other bs=1M count=17")
                changed = self.item(vm)
                vm.snapshot(changed.name)
                vm.rewind()
                vm.unmark()
                delta = self.compare(vm)
                first.delete()
                changed.delete()
                with delta.branch() as child:
                    child.checked("exec", cmd="test ! -e large && test ! -e other")
                    self.assertEqual(child.read("token"), "keep")
                delta.delete()

    def test_lost_or_replaced_predecessor_and_park(self):
        with Box() as vm:
            vm.write("x", "original")
            anchor, saved, next_save, parked = [self.item(vm) for _ in range(4)]
            vm.snapshot(anchor.name)
            vm.write("x", "changed")
            with self.assertRaises(ToolError):
                vm.snapshot(anchor.name)
            with anchor.branch() as other:
                self.assertEqual(other.read("x"), "original")
            # A different valid checkpoint has taken the same name.
            with Box() as other:
                other.write("x", "different")
                replaced = self.item(other)
                other.snapshot(replaced.name)
                os.replace(path(replaced), path(anchor))
            self.assertNotEqual(vm.snapshot(saved.name)["snapshot_method"], "previous")
            saved.delete()
            self.assertNotEqual(vm.snapshot(next_save.name)["snapshot_method"], "previous")
            r = vm.park(parked.name)
            if r["snapshot_method"] == "previous":
                self.assertEqual(r["ram_written_bytes"], 0)
            self.assertEqual(vm.info()["state"], "stopped")
            next_save.delete()
            vm.restore(parked.name)
            self.assertEqual(vm.read("x"), "changed")
            vm.restore(anchor.name)
            self.assertEqual(vm.read("x"), "different")
            with self.assertRaises(ValueError):
                vm.snapshot(key(), incremental=1)

    def test_templates_and_file_backing_after_removing_parent(self):
        with Box("ubuntu", memory=129) as parent:
            parent.write("x", "inherited")
            base = self.item(parent)
            parent.snapshot(base.name)
            with parent.template() as seed, seed.branch() as sealed, base.branch() as file:
                base.delete()
                for child in (file, sealed):
                    child.checked("exec", cmd="dd if=/dev/urandom of=data bs=1M count=23")
                    before = self.item(child)
                    child.snapshot(before.name)
                    child.rewind()
                    child.write("x", "after")
                    delta = self.compare(child)
                    before.delete()
                    with delta.branch() as grandchild:
                        self.assertEqual(grandchild.read("x"), "after")
                        grandchild.checked("exec", cmd="test ! -e data")
                    delta.delete()

    def test_device_and_cpu_write_logs_match_full_snapshots(self):
        opts = [dict(memory=161)]
        if (ROOT / "build/vmlinux-smp").exists():
            opts.append(dict(memory=193, cpus=4))
        if (ROOT / "build/kernels/ubuntu/initrd").exists():
            opts.append(dict(memory=385, cpus=4, kernel="ubuntu"))
        for config in opts:
            with self.subTest(**config), Box(**config) as vm:
                vm.checked("exec", cmd="echo ready >phase")
                anchor = self.item(vm)
                a = vm.snapshot(anchor.name, track_changes=True)
                self.assertTrue(a["tracking"])
                with self.assertRaises(ValueError):
                    vm.snapshot(key(), durable=False, track_changes=True)
                data = os.urandom(2**20 + 17)
                for i in range(3):
                    vm.put("large", data)
                    vm.checked("exec", cmd=f"echo {i} >phase; cp large other; rm large")
                    with self.assertRaises(ToolError):
                        vm.snapshot(anchor.name, track_changes=True)
                    # Preserve the dirty set across errors and staged commits.
                    vm.checked("exec", cmd="cp phase last")
                    delta = self.item(vm)
                    job = vm.begin_snapshot(delta.name, track_changes=True)
                    self.assertTrue(job.tracking)
                    job.result(30)
                    if job.reflink:
                        self.assertEqual(job.snapshot_method, "tracked")
                    full = self.item(vm)
                    vm.snapshot(full.name, incremental=False, track_changes=True)
                    self.assertEqual(payload(delta), payload(full))
                    anchor.delete()
                    anchor = full
                    with delta.branch() as child:
                        self.assertEqual(child.read("last"), str(i)+"\n")
                        self.assertEqual(child.get("other"), data)
                    delta.delete()
                vm.mark()
                vm.write("last", "discard")
                vm.rewind()
                marked = self.item(vm)
                self.assertFalse(vm.snapshot(marked.name, track_changes=True)["tracking"])
                vm.unmark()
                self.assertEqual(vm.read("last"), "2\n")
                self.compare(vm)

    def test_async_series_and_trim(self):
        with Box(memory=129) as vm:
            vm.checked("exec", cmd="dd if=/dev/urandom of=large bs=1M count=35")
            first = self.item(vm)
            vm.begin_snapshot(first.name, track_changes=True).result()
            vm.write("x", "next")
            second = self.item(vm)
            job = vm.begin_snapshot(second.name, track_changes=True)
            job.result()
            if job.reflink:
                self.assertEqual(job.snapshot_method, "tracked")
            first.delete()
            vm.checked("exec", cmd="rm large")
            vm.trim()
            after = self.item(vm)
            self.assertNotEqual(vm.snapshot(after.name)["snapshot_method"], "tracked")
            baseline = self.item(vm)
            vm.snapshot(baseline.name, incremental=False)
            self.assertEqual(payload(after), payload(baseline))
            second.delete()
            with after.branch() as child:
                child.checked("exec", cmd="test ! -e large")
                self.assertEqual(child.read("x"), "next")

    @unittest.skipUnless((ROOT / "build/vmlinux-storage").exists(), "make storage")
    def test_rolling_disk_image(self):
        drive = Volume.create(key(), 64)
        self.addCleanup(remove, drive)
        with Box(volume=drive, memory=129) as vm:
            vm.checked("exec", cmd="dd if=/dev/urandom of=/data/test bs=1M count=7 && sync")
            initial = self.item(vm)
            vm.snapshot(initial.name)
            drive.delete()
            with vm.fork() as child:
                for guest, token in [(vm, "parent"), (child, "child")]:
                    previous = self.item(guest)
                    guest.snapshot(previous.name)
                    guest.checked("exec", cmd=f"echo {token} >/data/test && sync")
                    retained = self.compare(guest)
                    previous.delete()
                    with retained.branch() as verified:
                        self.assertEqual(verified.checked("exec", cmd="cat /data/test")["stdout"],
                                         token + "\n")
                    retained.delete()
            with initial.branch() as restored:
                restored.checked("exec", cmd='test "$(wc -c </data/test)" -eq 7340032')
