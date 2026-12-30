"""One-guest service control, including process trees during a patch export."""
import asyncio
import unittest
from unittest.mock import patch

from bloodbox import Box, AsyncBox, ToolError, ROOT
from sdk.changes import capture

WRITER = "while :; do echo a >> events; sleep 0.01; done & wait"


class Freeze(unittest.TestCase):
    def wait_for_write(self, vm, path, before):
        # A thaw makes the writers runnable. It does not reserve a time
        # slice for a particular task. Keep the 75 ms measurement separate
        # in bench/freeze.py and require visible progress within one second.
        for _ in range(40):
            vm.advance(25)
            data = vm.read(path)
            if len(data) > len(before):
                self.assertTrue(data.startswith(before))
                return
        self.fail(f"writer made no progress after thawing {path!r}, jobs={vm.jobs()}")

    def test_scopes_and_forks(self):
        profiles = [{}]
        if (ROOT / "build/kernels/ubuntu/initrd").is_file():
            profiles.append({"kernel":"ubuntu", "cpus":4})
        for options in profiles:
            with self.subTest(**options), Box(**options) as vm:
                self.assertEqual(vm.jobs(), [])
                running = vm.start_job(WRITER, slot=2)
                with vm.start_job("printf done; exit 42", slot=8) as finished:
                    vm.advance(100)
                    self.assertTrue(running.pause()["paused"])
                    self.assertTrue(running.pause()["paused"])
                    original = vm.read("events")
                    self.assertGreater(len(original), 0)
                    busy, done = vm.jobs()
                    self.assertEqual((busy["slot"], busy["running"], busy["paused"]), (2,True,True))
                    self.assertGreater(busy["pid"],1)
                    self.assertEqual((done["slot"], done["code"], done["stdout_bytes"]), (8,42,4))
                    self.assertEqual(finished.wait()["stdout"], "done")
                    with self.assertRaises(ToolError):
                        finished.pause()
                    self.assertTrue(running.poll()["paused"])
                    vm.advance(110)
                    self.assertEqual(vm.read("events"), original)
                    with vm.fork() as child:
                        self.assertEqual(child.jobs(), vm.jobs())
                        self.assertFalse(child.job(2).resume()["paused"])
                        self.wait_for_write(child, "events", original)
                        child.rewind()
                        self.assertEqual(child.read("events"), original)
                        self.assertTrue(child.job(2).poll()["paused"])
                    self.assertEqual(vm.read("events"), original)
                self.assertTrue(running.stop()["ok"])
                self.assertEqual(vm.jobs(), [])
                with self.assertRaises(ValueError):
                    running.resume()
                with vm.start_job("echo reused", slot=2) as new:
                    self.assertEqual(new.wait()["stdout"], "reused\n")

    def test_writers_restore_on_success_and_error(self):
        with Box() as vm:
            writer = vm.start_job(WRITER)
            idle = vm.start_job("sleep 30", slot=6)
            idle.pause()
            vm.checked("shell", source="while :; do echo b >> more; sleep 0.01; done &")
            vm.advance(80)

            def during(box, **kwargs):
                self.assertTrue(all(j["paused"] for j in box.jobs()))
                files = box.read_many(["events","more"])
                box.advance(90)
                self.assertEqual(files, box.read_many(["events","more"]))
                self.assertFalse(box.shell(":")["ok"])
                return capture(box, **kwargs)

            with patch("sdk.changes.capture", side_effect=during):
                saved = vm.export_changes()
                self.assertEqual(len(saved.files),2)
                with self.assertRaisesRegex(ValueError, "max_bytes"):
                    vm.export_changes(max_bytes=1)
            self.assertTrue(idle.poll()["paused"])
            self.assertFalse(writer.poll()["paused"])
            for f in saved.files:
                self.wait_for_write(vm, f.path, f.current.data.decode())
            vm.cell_close()
            writer.stop()
            idle.stop()
            self.assertEqual(vm.jobs(), [])

    def test_async(self):
        async def service():
            async with AsyncBox() as vm:
                async with await vm.start_job("sleep 90") as job:
                    self.assertTrue((await job.pause())["paused"])
                    self.assertTrue((await vm.jobs())[0]["paused"])
                    self.assertFalse((await job.resume())["paused"])
                self.assertEqual(await vm.jobs(), [])
        asyncio.run(service())
