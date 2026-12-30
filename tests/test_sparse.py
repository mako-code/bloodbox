"""Large write sets, nested rollback and cross-policy snapshot compatibility."""
import hashlib
from pathlib import Path
import unittest
import uuid

from bloodbox import Box, Snapshot, ROOT


def key():
    return "ram-" + uuid.uuid4().hex


def delete(item):
    if item in Snapshot.list():
        item.delete()


def checksum(vm, path):
    return vm.checked("exec", cmd=f"sha256sum {path}", timeout_ms=30000)["stdout"].split()[0]


class SparseRam(unittest.TestCase):
    def test_select(self):
        for size, setting, expected in ((64, None, False), (64, True, True),
                                        (96, None, True), (97, False, False)):
            with self.subTest(memory=size, policy=setting), Box(
                    memory=size, sparse_ram=setting) as vm:
                self.assertEqual(vm.info()["sparse_mib"] > 0, expected)
                vm.checked("ping")
                with vm.template() as seed, seed.branch() as child:
                    self.assertIs(child.sparse_ram, setting)
                    self.assertEqual(child.info()["sparse_mib"] > 0, expected)
                    child.checked("exec", cmd="printf hello")
        with self.assertRaises(ValueError):
            Box(sparse_ram="auto")

    def test_repeated_rollback(self):
        # The file spans both 4 KiB and 2 MiB page boundaries and contains
        # nonzero bytes everywhere, so losing a page cannot pass by accident.
        data = bytes(range(1, 252)) * 139267
        digest = hashlib.sha256(data).hexdigest()
        opts = {"memory": 193, "cpus": 4 if (ROOT/"build/vmlinux-smp").exists() else 1}
        for mode in ("huge", "small"):
            with self.subTest(mode=mode), Box(**opts, page_policy=mode) as parent:
                parent.write("config", "parent")
                parent.mark()
                parent.put("seed", data)
                self.assertEqual(checksum(parent, "seed"), digest)
                with parent.fork() as vm:
                    self.assertEqual(checksum(vm, "seed"), digest)
                    vm.checked("exec", cmd="rm seed && printf start >config")
                    vm.mark()
                    vm.put("work", data)
                    self.assertEqual(checksum(vm, "work"), digest)
                    # A patch can use its own temporary, inner savepoint.
                    reply = vm.patch([dict(path="config", old="start", data="test")],
                                     check="rm work; dd if=/dev/zero of=other bs=1M count=40; exit 1",
                                     timeout_ms=30000)
                    self.assertFalse(reply["patch"]["committed"])
                    self.assertEqual(vm.read("config"), "start")
                    self.assertEqual(checksum(vm, "work"), digest)
                    vm.checked("exec", cmd="test ! -e other")
                    vm.rewind()
                    vm.checked("exec", cmd="test ! -e work && test ! -e seed")
                    vm.unmark()
                    vm.rewind()
                    self.assertEqual(vm.read("config"), "parent")
                    self.assertEqual(checksum(vm, "seed"), digest)
                parent.rewind()
                parent.checked("exec", cmd="test ! -e seed")
                parent.unmark()

    def test_private_undo_under_memory_churn(self):
        # Exercise all four backing cases, including pages allocated only
        # inside a failed attempt and DMA through the stock Linux driver.
        for kernel in [None] + (["ubuntu"] if (ROOT/"build/kernels/ubuntu/initrd").exists() else []):
            opts = dict(kernel=kernel, memory=384 if kernel else 161,
                        cpus=2 if (ROOT/"build/vmlinux-smp").exists() else 1)
            with self.subTest(kernel=kernel), Box(**opts) as parent:
                parent.checked("exec",cmd="dd if=/dev/urandom of=seed bs=1M count=13")
                base = checksum(parent,"seed")
                with parent.fork() as child:
                    for current in (parent, child):
                        for outer in (False, True):
                            if outer:
                                current.mark()
                            current.write("token", "keep")
                            for i in range(3):
                                attempt = current.trial("set -e; rm token; "
                                    "dd if=/dev/urandom of=seed bs=1M count=25 2>/dev/null; "
                                    "dd if=/dev/zero of=more bs=1M count=17 2>/dev/null; "
                                    "sha256sum seed", timeout_ms=30000)
                                self.assertTrue(attempt["ok"],attempt)
                                self.assertNotEqual(base,attempt["stdout"].split()[0])
                                self.assertEqual(checksum(current,"seed"),base)
                                self.assertEqual(current.read("token"),"keep")
                                current.checked("exec",cmd="test ! -e more")
                            current.checked("exec",cmd="rm token")
                            if outer:
                                current.rewind()
                                current.unmark()
                                self.assertEqual(checksum(current,"seed"),base)
                                current.checked("exec", cmd="test ! -e token && test ! -e more")
                        with current.fork() as restored:
                            self.assertEqual(checksum(restored,"seed"),base)
                            restored.checked("exec", cmd="test ! -e token && test ! -e more")

    def test_incremental_after_reclaim(self):
        options = dict(memory=257, cpus=1)
        first = Snapshot("alpine", key(), **options)
        full = Snapshot("alpine", key(), **options)
        small = Snapshot("alpine", key(), **options)
        for snapshot in (first, full, small):
            self.addCleanup(delete, snapshot)
        with Box(**options, sparse_ram=False) as vm:
            vm.write("token", "initial")
            vm.snapshot(first.name)
        with Box(**options, sparse_ram=True, snapshot=first.name) as vm:
            self.assertGreater(vm.info()["sparse_mib"], 64)
            vm.checked("exec", cmd="dd if=/dev/urandom of=large bs=1M count=65", timeout_ms=30000)
            signature = checksum(vm, "large")
            vm.mark()
            vm.checked("exec", cmd="dd if=/dev/zero of=large bs=1M count=77", timeout_ms=30000)
            vm.rewind()
            self.assertEqual(checksum(vm, "large"), signature)
            vm.unmark()
            vm.snapshot(full.name)
            vm.rewind()
            vm.checked("exec", cmd="test ! -e large")
            vm.write("token", "clean")
            vm.snapshot(small.name)
        first.delete()
        with Box(**options, sparse_ram=False, snapshot=full.name) as vm:
            self.assertEqual(checksum(vm, "large"), signature)
            self.assertEqual(vm.read("token"), "initial")
        with small.branch() as vm:
            self.assertEqual(vm.read("token"), "clean")
            vm.checked("exec", cmd="test ! -e large")
            # Checkpointing after a reset must leave the empty window sparse.
            self.assertLess(small.describe()["allocated_bytes"], full.describe()["allocated_bytes"] - 32*2**20)
