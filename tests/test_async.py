"""Cancellation, speculative edits and parallel branches in real KVM guests."""
import asyncio
from pathlib import Path
import unittest

from bloodbox import AsyncBox, ROOT


def alive(pid):
    return Path(f"/proc/{pid}").exists()


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_inflight_and_queue(self):
        for mode in ("pipe", "shared"):
            with self.subTest(mode=mode):
                async with AsyncBox(transport=mode) as vm:
                    self.assertTrue(alive(vm.pid))
                    first = asyncio.create_task(vm.exec("sleep 30", timeout_ms=60000))
                    await asyncio.sleep(.075)
                    queued = asyncio.create_task(vm.exec("echo second"))
                    await asyncio.sleep(.01)
                    queued.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await queued
                    self.assertTrue(alive(vm.pid))
                    ready = asyncio.create_task(vm.info())
                    first.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(first, 3)
                    with self.assertRaisesRegex(RuntimeError, "closed"):
                        await ready
                    self.assertFalse(alive(vm.pid))
                    self.assertTrue(vm.closed)
                await vm.close()

    async def test_recoverable_deadline_and_lock(self):
        async with AsyncBox() as vm:
            self.assertTrue((await vm.exec("sleep 4",timeout_ms=50))["timed_out"])
            await vm.write("x", "base")
            async with vm.attempt():
                await vm.write("x", "temporary")
                outsider = asyncio.create_task(vm.read("x"))
                self.assertEqual(await vm.read("x"), "temporary")
                self.assertFalse(outsider.done())
                with self.assertRaises(ValueError):
                    await vm.mark()
                with self.assertRaises(ValueError):
                    async with vm.attempt():
                        self.fail("unexpected nested transaction")
            self.assertEqual(await asyncio.wait_for(outsider, 3), "base")
            async with vm.attempt() as changes:
                await vm.write("x", "changed")
                changes.commit()
            self.assertEqual(await vm.read("x"), "changed")
            async with await vm.fork() as child:
                self.assertEqual(await child.read("x"), "changed")
                await child.put("result",b"data"*65536)
                self.assertEqual(await child.get("result"),b"data"*65536)
            self.assertFalse((await vm.call("read",path="result"))["ok"])

    async def test_parallel_branches(self):
        async with AsyncBox("ubuntu") as vm:
            await vm.write("x", "pristine")
            seed = await vm.template(warmup="cat x")
        active, peak, seen = set(), 0, []
        async def run(child, item):
            nonlocal peak
            try:
                active.add(child.pid)
                seen.append(child.pid)
                peak = max(peak,len(active))
                self.assertEqual(await child.read("x"),"pristine")
                await child.write("x",str(item))
                await asyncio.sleep(.04)
                return (await child.exec("cat x"))["stdout"]
            finally:
                active.discard(child.pid)
        async with seed:
            results = await seed.map((i for i in range(12)), run, concurrency=3)
            self.assertEqual(results, list(map(str, range(12))))
            self.assertLessEqual(peak, 3)
            self.assertGreater(peak, 1)
            self.assertFalse(any(map(alive, seen)))
            with self.assertRaises(ValueError):
                await seed.map([],run,concurrency=0)
            async with await seed.branch() as vm:
                self.assertEqual(await vm.read("x"), "pristine")

    async def test_failure_closes_siblings(self):
        async with AsyncBox() as vm:
            async with await vm.template() as seed:
                pids = []
                started = asyncio.Event()
                async def run(child,item):
                    pids.append(child.pid)
                    if len(pids) == 3:
                        started.set()
                    if item == 1:
                        await started.wait()
                        raise RuntimeError("expected")
                    await child.exec("sleep 30",timeout_ms=60000)
                with self.assertRaisesRegex(RuntimeError,"expected"):
                    await asyncio.wait_for(seed.map(range(8),run,concurrency=3),5)
                self.assertEqual(len(pids),3)
                self.assertFalse(any(map(alive,pids)))
                self.assertTrue((await vm.exec("true"))["ok"])

    async def test_abort(self):
        async with AsyncBox() as vm:
            current = asyncio.create_task(vm.exec("sleep 30", timeout_ms=60000))
            await asyncio.sleep(.05)
            await asyncio.wait_for(vm.abort(),3)
            with self.assertRaises(RuntimeError):
                await current
            self.assertFalse(alive(vm.pid))

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "run make dev-images")
    async def test_branch_live_interpreter(self):
        async with AsyncBox("python", memory=192) as vm:
            await vm.python("items = []")
            async with await vm.template() as seed:
                async def run(child, i):
                    return (await child.python(f"items.append({i});print(items)"))["stdout"]
                results = await seed.map(range(5),run)
                self.assertEqual(results,[f"[{i}]\n" for i in range(5)])
            self.assertEqual((await vm.python("print(items)"))["stdout"], "[]\n")
        self.assertFalse(alive(vm.pid))
