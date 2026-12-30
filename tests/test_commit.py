"""The caller resumes after capture. Publication requires a successful flush."""
import asyncio
import os
import threading
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Box, AsyncBox, Snapshot, ToolError, ROOT


def tag():
    return "staged-" + uuid.uuid4().hex


def delete_if_present(snapshot):
    try:
        snapshot.delete()
    except FileNotFoundError:
        pass


def delay(flush, start, release):
    def commit(fd):
        start.set()
        if not release.wait(20):
            raise TimeoutError("test never released disk flush")
        flush(fd)
    return commit


class Publication(unittest.TestCase):
    def test_invisible_until_synced_and_survives_exit(self):
        started, release = threading.Event(), threading.Event()
        snap = Snapshot("alpine", tag())
        self.addCleanup(delete_if_present, snap)
        with patch("sdk.commit.os.fdatasync", delay(os.fdatasync, started, release)):
            try:
                with Box() as vm:
                    vm.write("x", b"captured")
                    job = vm.begin_snapshot(snap.name)
                    self.assertTrue(started.wait(5))
                    self.assertFalse(job.done())
                    with self.assertRaises(TimeoutError):
                        job.result(timeout=.001)
                    vm.write("x", b"later")
                    self.assertEqual(vm.read("x"), "later")
                    self.assertNotIn(snap, vm.snapshots())
                    self.assertFalse(vm.call("restore", name=snap.name)["ok"])
                    self.assertEqual(vm.read("x"), "later")
            finally:
                release.set()
            self.assertEqual(job.result(timeout=10), snap)
        self.assertTrue(job.done())
        self.assertGreater(job.capture_us, 0)
        with snap.branch() as child:
            self.assertEqual(child.read("x"), "captured")

    def test_collision_and_failure_preserve_previous_snapshot(self):
        snap = Snapshot("ubuntu", tag())
        self.addCleanup(delete_if_present, snap)
        before = set((ROOT / "state").glob(".saving-*"))
        with Box("ubuntu") as vm:
            vm.write("check", b"first")
            vm.begin_snapshot(snap.name).result()
            vm.write("check", b"second")
            with self.assertRaises(FileExistsError):
                vm.begin_snapshot(snap.name).result()
            with patch("sdk.commit.os.fdatasync", side_effect=OSError("cannot flush")):
                missing = tag()
                with self.assertRaisesRegex(OSError, "cannot flush"):
                    vm.begin_snapshot(missing).result()
                self.assertNotIn(Snapshot("ubuntu", missing), vm.snapshots())
            for _ in range(5):
                with self.assertRaisesRegex(ToolError, "warmup"):
                    vm.begin_snapshot(tag(), warmup="exit 9")
            vm.restore(snap.name)
            self.assertEqual(vm.read("check"), "first")
        self.assertEqual(set((ROOT / "state").glob(".saving-*")), before)

    def test_backpressure_and_concurrent_same_name(self):
        started, release = threading.Event(), threading.Event()
        snap = Snapshot("alpine", tag())
        self.addCleanup(delete_if_present, snap)
        with patch("sdk.commit.os.fdatasync", delay(os.fdatasync, started, release)):
            with Box() as vm:
                jobs = []
                try:
                    for i in range(4):
                        vm.write("x", str(i))
                        jobs.append(vm.begin_snapshot(snap.name))
                    with self.assertRaises(BlockingIOError):
                        vm.begin_snapshot(tag())
                finally:
                    release.set()
            winners = []
            for i, job in enumerate(jobs):
                try:
                    job.result()
                    winners.append(i)
                except FileExistsError:
                    pass
        self.assertEqual(len(winners), 1)
        with snap.branch() as vm:
            self.assertEqual(vm.read("x"), str(winners[0]))


class AsyncPublication(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_wait_can_be_retried(self):
        started, release = threading.Event(), threading.Event()
        snap = Snapshot("alpine", tag())
        self.addCleanup(delete_if_present, snap)
        with patch("sdk.commit.os.fdatasync", delay(os.fdatasync, started, release)):
            try:
                async with AsyncBox() as vm:
                    await vm.write("x", b"before")
                    pending = await vm.begin_snapshot(snap.name)
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(pending, timeout=.005)
                    await vm.write("x", b"after")
            finally:
                release.set()
            self.assertEqual(await pending, snap)
        with snap.branch() as vm:
            self.assertEqual(vm.read("x"), "before")
