"""Eager, bounded single-use VMs with workload probes and cancellation."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
import uuid

from bloodbox import Box, AsyncBox, System, ROOT, ToolError, Volume


def active(pid):
    return Path(f"/proc/{pid}").exists()


class PoolTests(unittest.TestCase):
    def test_validate_rewind_and_warmup(self):
        def probe(child):
            self.assertEqual(child.read("token"), "base")
            child.write("token", "probe")
            child.put("test", b"x")
            self.assertTrue(child.shell("x=probe")["ok"])
            child.popen("echo pending")
            with self.assertRaises(ValueError):
                child.mark()
            with self.assertRaises(ValueError):
                child.restore("other")
            with self.assertRaises(ValueError):
                child.template()
            with self.assertRaises(ValueError):
                child.snapshot("unpublished")
            self.assertEqual(child.get("test"), b"x")
        with Box() as source:
            source.write("token", "base")
            source.shell("x=base")
            with source.template() as seed:
                with self.assertRaises(ValueError):
                    seed.pool(True)
                with self.assertRaises(TypeError):
                    seed.pool(1, probe=10)
                with self.assertRaises(ToolError):
                    seed.pool(1, probe="exit 9")
                with self.assertRaises(ValueError):
                    seed.pool(2, probe=lambda child: child.exec("exit 4"))
                async def wrong(child):
                    return True
                with self.assertRaises(TypeError):
                    seed.pool(1, probe=wrong)
                pool = seed.pool(2, probe=probe, warmup="cat token >initializer")
        with pool:
            self.assertEqual((pool.size, pool.available), (2, 2))
            with pool.acquire(timeout=0) as a, pool.acquire(timeout=0) as b:
                self.assertEqual(pool.available, 0)
                for child in (a,b):
                    self.assertEqual(child.shell('echo "$x"')["stdout"], "base\n")
                    self.assertEqual(child.read("initializer"), "base")
                    self.assertFalse(child.call("read", path="test")["ok"])
                    self.assertEqual(child.processes(), [])
                a.write("token", "user")
            self.assertFalse(active(a.process.pid))
            with pool.acquire(timeout=10) as c:
                self.assertEqual(c.read("token"), "base")
        self.assertEqual(pool.available, 0)

    @unittest.skipUnless((ROOT/"build/systems/alpine.ext4").is_file(), "run make systems")
    def test_system_and_private_disk(self):
        disk = Volume.import_raw("pool-"+uuid.uuid4().hex, ROOT/"build/systems/alpine.ext4")
        self.addCleanup(disk.delete)
        def probe(child):
            child.shell("printf changed >/tmp/value; sync")
            self.assertIn("changed",child.shell("cat /tmp/value")["stdout"])
        with System(disk, kernel=None) as vm:
            vm.expect(b"bb# ", timeout_ms=30000)
            self.assertTrue(vm.shell("printf original >/tmp/value")["ok"])
            with vm.template() as template:
                with self.assertRaises(ValueError):
                    template.pool(1, probe="touch test")
                with template.pool(1, probe=probe) as ready, ready.acquire() as b:
                    self.assertIn("original", b.shell("cat /tmp/value")["stdout"])


class AsyncPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_releases_waiters_and_keeps_lease(self):
        seen = []
        async def probe(child):
            seen.append(child.pid)
            await child.write("value", "probe")
            await child.checked("exec", cmd="echo touched >dirty")
        async with AsyncBox() as vm:
            await vm.write("value", "base")
            async with await vm.template() as seed:
                pool = await seed.pool(2, warmup="cat value >ready", probe=probe)
        async with pool:
            self.assertEqual((pool.size, pool.available), (2, 2))
            async with pool.acquire(timeout=0) as a, pool.acquire() as b:
                self.assertEqual(pool.available, 0)
                self.assertEqual(await a.read("ready"), "base")
                self.assertFalse((await b.call("read", path="dirty"))["ok"])
                for timeout in [0, .002]:
                    with self.assertRaises(TimeoutError):
                        async with pool.acquire(timeout=timeout):
                            self.fail("overcommitted")
                async def blocked():
                    async with pool.acquire():
                        self.fail("unexpected lease")
                waiters = [asyncio.create_task(blocked()) for _ in range(10)]
                await asyncio.sleep(0)
                waiters[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiters[0]
                await asyncio.gather(pool.close(), pool.close())
                for w in waiters[1:]:
                    with self.assertRaises(RuntimeError):
                        await w
                self.assertEqual(await b.read("value"), "base")
                self.assertTrue(active(a.pid))
            self.assertTrue(all(not active(pid) for pid in seen))
            with self.assertRaises(RuntimeError):
                await blocked()

    async def test_waiting_never_exhausts_the_executor(self):
        # If acquisitions block in to_thread, queued leases will deadlock
        # the only thread allowed to run tools, close guests and refill.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        async with AsyncBox() as vm:
            await vm.write("value", "initial")
            async with await vm.template() as seed:
                pool = await seed.pool(2, warmup=None, probe="echo changed >value")
        async with pool:
            async def lease(index):
                async with pool.acquire(timeout=15) as guest:
                    self.assertEqual(await guest.read("value"), "initial")
                    await guest.write("value", str(index))
                    self.assertEqual(await guest.read("value"), str(index))
                    return guest.pid
            ids = await asyncio.wait_for(asyncio.gather(*(lease(i) for i in range(24))), timeout=30)
        self.assertEqual(len(set(ids)), 24)
        self.assertFalse(any(map(active, ids)))

    async def test_probe_failure_and_replacement(self):
        pids = []
        async def probe(vm):
            pids.append(vm.pid)
            if len(pids) == 2:
                return False
        async with AsyncBox() as parent, await parent.template() as seed:
            with self.assertRaises(ToolError):
                await seed.pool(2, probe="exit 7")
            async with await seed.pool(1, probe=probe) as pool:
                async with pool.acquire() as first:
                    self.assertEqual(first.pid, pids[0])
                with self.assertRaisesRegex(ValueError, "probe failed"):
                    async with pool.acquire():
                        self.fail("failed probe became a lease")
                async with pool.acquire() as third:
                    self.assertEqual(third.pid, pids[2])
                    self.assertFalse(active(pids[1]))
        self.assertFalse(any(map(active, pids)))

    async def test_cancel_during_setup_checkout_and_refill(self):
        started = asyncio.Event()
        seen = []
        async def blocked(child):
            seen.append(child.pid)
            started.set()
            await asyncio.Event().wait()
        async with AsyncBox() as parent, await parent.template() as seed:
            work = asyncio.create_task(seed.pool(3, probe=blocked))
            await asyncio.wait_for(started.wait(), timeout=10)
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertFalse(any(map(active, seen)))
            started.clear()
            first = True
            async def probe(child):
                nonlocal first
                if first:
                    first = False
                else:
                    await blocked(child)
            inside = asyncio.Event()
            async with await seed.pool(1, probe=probe) as pool:
                async def consume():
                    async with pool.acquire() as guest:
                        seen.append(guest.pid)
                        inside.set()
                        await guest.exec("sleep 30", timeout_ms=40000)
                task = asyncio.create_task(consume())
                await inside.wait()
                await asyncio.sleep(.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(started.wait(), timeout=10)
            self.assertFalse(any(map(active, seen)))
            async with await seed.branch() as intact:
                self.assertTrue((await intact.exec(":"))["ok"])
