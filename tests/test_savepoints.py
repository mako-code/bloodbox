"""Nested savepoints are local to one controller, in strict stack order."""
import asyncio
import sys
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Box, AsyncBox, ToolError


class Savepoints(unittest.TestCase):
    def test_nested_edit_and_interpreter(self):
        for image in ("alpine", "ubuntu"):
            with self.subTest(image=image), Box(image, checkpoints=True) as vm:
                self.assertEqual(vm.info()["savepoint_depth"], 0)
                vm.write("x", "base")
                vm.checked("shell", source="n=17")
                vm.mark()
                self.assertTrue(vm.batch([dict(op="write", path="x", data="outer")],
                                         atomic=True)[0]["ok"])
                with vm.savepoint():
                    vm.checked("shell", source="n=33")
                    with vm.savepoint() as keep:
                        vm.write("x", "inner")
                        vm.checked("shell", source="n=44")
                        keep.commit()
                    self.assertEqual(vm.read("x"), "inner")
                    self.assertEqual(vm.shell("echo $n")["stdout"], "44\n")
                    with self.assertRaisesRegex(RuntimeError, "cancel"):
                        with vm.savepoint() as cancel:
                            vm.write("x", "canceled")
                            cancel.commit()
                            raise RuntimeError("cancel")
                    self.assertEqual(vm.read("x"), "inner")
                    self.assertEqual(vm.info()["savepoint_depth"], 1)
                    self.assertTrue(vm.trial("n=55; echo bad >x", language="shell")["ok"])
                    failed = vm.batch([dict(op="write", path="x", data="z"),
                                       dict(op="exec", cmd="exit 9")], atomic=True)
                    self.assertFalse(failed[-1]["ok"])
                    self.assertEqual(vm.read("x"), "inner")
                    self.assertTrue(vm.batch([dict(op="write", path="y", data="kept")],
                                              atomic=True)[0]["ok"])
                    self.assertEqual(vm.read("y"), "kept")
                    self.assertFalse(vm.call("unmark")["ok"])
                    self.assertFalse(vm.call("rewind")["ok"])
                    self.assertFalse(vm.call("mark")["ok"])
                self.assertEqual(vm.read("x"), "outer")
                self.assertTrue(vm.exec("test ! -e y")["ok"])
                self.assertEqual(vm.shell("echo $n")["stdout"], "17\n")
                vm.rewind()
                self.assertEqual(vm.read("x"), "base")
                vm.unmark()
                self.assertEqual(vm.info()["savepoint_depth"], 0)

    def test_bound_and_order(self):
        with Box(checkpoints=True) as vm:
            vm.write("n", "0")
            stack = []
            for n in range(1, 17):
                stack.append(vm.create_savepoint())
                vm.write("n", str(n))
            self.assertEqual(len(set(stack)), 16)
            self.assertEqual(vm.info()["savepoint_depth"], 16)
            self.assertFalse(vm.call("savepoint")["ok"])
            self.assertTrue(vm.trial("echo wrong >n")["ok"])
            self.assertEqual(vm.read("n"), "16")
            for op in ("rollback", "release"):
                self.assertFalse(vm.call(op, ticket=stack[0])["ok"])
                self.assertFalse(vm.call(op)["ok"])
                self.assertFalse(vm.call(op, ticket=0)["ok"])
                self.assertFalse(vm.call(op, ticket=2147483648)["ok"])
            for bad in (True, 1.0, "1", 0, -1, 2147483648, None):
                for method in (vm.release, vm.rollback):
                    with self.assertRaises(ValueError):
                        method(bad)
            self.assertEqual(vm.read("n"), "16")
            for n in reversed(range(16)):
                ticket = stack[n]
                reply = vm.rollback(ticket)
                self.assertEqual((reply["ticket"], reply["savepoint_depth"]), (ticket, n))
                self.assertGreaterEqual(reply["rewind_us"], 0)
                self.assertEqual(vm.read("n"), str(n))
                self.assertFalse(vm.call("release", ticket=ticket)["ok"])
            again = vm.create_savepoint()
            self.assertNotIn(again, stack)
            vm.write("n", "next")
            with self.assertRaises(ToolError):
                vm.rollback(stack[0])
            self.assertEqual(vm.release(again)["savepoint_depth"], 0)
            self.assertEqual(vm.read("n"), "next")

    def test_independent_snapshots_and_branches(self):
        with Box(checkpoints=True) as vm:
            vm.write("x", "base")
            name = "snap-" + uuid.uuid4().hex
            with vm.savepoint():
                vm.write("x", "one")
                with vm.savepoint():
                    vm.write("x", "two")
                    with vm.fork() as child:
                        self.assertEqual(child.info()["savepoint_depth"], 0)
                        self.assertEqual(child.read("x"), "two")
                        with child.savepoint():
                            child.write("x", "child")
                        self.assertEqual(child.read("x"), "two")
                    vm.snapshot(name)
                    self.assertFalse(vm.call("restore", name=name)["ok"])
                self.assertEqual(vm.read("x"), "one")
            try:
                self.assertEqual(vm.read("x"), "base")
                vm.restore(name)
                self.assertEqual(vm.read("x"), "two")
                self.assertEqual(vm.info()["savepoint_depth"], 0)
            finally:
                vm.delete(name)

    def test_refuse_old_mac_controller(self):
        kw = {} if sys.platform == "darwin" else {"transport":"pipe"}
        with Box(checkpoints=True, **kw) as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_savepoints_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok":True}) as wire):
                for op in ("savepoint", "release", "rollback"):
                    with self.assertRaises(NotImplementedError):
                        vm.call(op)
                    wire.assert_called_once_with("info", {})
                    wire.reset_mock()


class AsyncSavepoints(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_and_exclusion(self):
        async with AsyncBox(checkpoints=True) as vm:
            await vm.write("x", "start")
            entered = asyncio.Event()
            async def experiment():
                async with vm.savepoint() as outer:
                    await vm.write("x", "outer")
                    async with vm.savepoint() as inner:
                        await vm.write("x", "inner")
                        inner.commit()
                    self.assertEqual(await vm.read("x"), "inner")
                    outer.commit()
                    entered.set()
                    await asyncio.Event().wait()
            task = asyncio.create_task(experiment())
            await asyncio.wait_for(entered.wait(), 10)
            other = asyncio.create_task(vm.read("x"))
            await asyncio.sleep(.01)
            self.assertFalse(other.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(await asyncio.wait_for(other, 10), "start")
            one = await vm.create_savepoint()
            two = await vm.create_savepoint()
            await vm.write("x", "two")
            await vm.release(two)
            await vm.rollback(one)
            self.assertEqual(await vm.read("x"), "start")
