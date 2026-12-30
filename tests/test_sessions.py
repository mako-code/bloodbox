"""Reusable controller sessions. No object from a spent checkout may issue I/O."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import threading
import unittest
import uuid

from bloodbox import Box, AsyncBox, ROOT, System, ToolError


class Sessions(unittest.TestCase):
    def test_interactive_and_stale_clients(self):
        transports = ["pipe"] if sys.platform == "darwin" else ["pipe", "shared"]
        for transport in transports:
            with self.subTest(transport=transport), Box("alpine", checkpoints=True, transport=transport) as source:
                source.write("plan", "original")
                source.checked("shell", source="n=14")
                with source.template() as seed:
                    pool = seed.sessions(probe="echo fail >plan")
            with pool:
                self.assertEqual(pool.available, 1)
                with pool.acquire() as trial:
                    self.assertEqual(pool.available, 0)
                    pid = trial.process.pid
                    self.assertEqual(trial.read("plan"), "original")
                    trial.write("plan", "revised")
                    trial.checked("shell", source="n=23")
                    with trial.savepoint():
                        trial.write("plan", "discard")
                    self.assertEqual(trial.read("plan"), "revised")
                    self.assertEqual(trial.shell("echo $n")["stdout"], "23\n")
                    proc = trial.popen(["cat"])
                    for op in ("mark", "rewind", "unmark", "restore", "pause", "stop", "boot"):
                        with self.assertRaises(ValueError):
                            trial.call(op)
                    with self.assertRaises(ValueError):
                        trial.call("trial", cmd="echo stale", to_mark=True)
                    with self.assertRaises(TimeoutError), pool.acquire(timeout=0):
                        pass
                self.assertTrue(trial.closed)
                self.assertEqual(pool.available, 1)
                with pool.acquire() as again:
                    self.assertIsNot(again, trial)
                    self.assertEqual(again.process.pid, pid)
                    self.assertEqual(again.read("plan"), "original")
                    self.assertEqual(again.shell("echo $n")["stdout"], "14\n")
                    self.assertEqual(again.processes(), [])
                    with again.popen(["cat"]) as current:
                        self.assertEqual(current.slot, proc.slot)
                        for op in (proc.kill, lambda: trial.write("plan", "stale"),
                                   lambda: trial.exec_bytes("echo lost"),
                                   lambda: trial.batch([dict(op="exec", cmd="echo leaked >plan")])):
                            with self.assertRaisesRegex(RuntimeError, "checkout has ended"):
                                op()
                        trial.close()
                        self.assertEqual(again.read("plan"), "original")
                        self.assertTrue(current.io(b"keep").running)

    def test_replacement_and_close_during_checkout(self):
        with Box("ubuntu", checkpoints=True) as source, source.template() as seed:
            for size in (True, 0, 257, 1.5):
                with self.assertRaises(ValueError):
                    seed.sessions(size)
            for probe in ("", 1, False):
                with self.assertRaises(TypeError):
                    seed.sessions(probe=probe)
            with self.assertRaises(ToolError):
                seed.sessions(probe="false")
            with self.assertRaisesRegex(ValueError, "closed its worker"):
                seed.sessions(probe=lambda vm: vm.close())
            with seed.sessions(probe=None) as pool:
                with self.assertRaisesRegex(LookupError, "cancel"):
                    with pool.acquire() as first:
                        pid = first.process.pid
                        first.write("attempt", "dirty")
                        raise LookupError("cancel")
                with pool.acquire(timeout=20) as second:
                    self.assertNotEqual(second.process.pid, pid)
                    self.assertTrue(second.exec("test ! -e attempt")["ok"])
                    second.close()
                with self.assertRaises(ToolError):
                    with pool.acquire(timeout=20) as third:
                        third.create_savepoint()
                with pool.acquire(timeout=20) as last:
                    pool.close()
                    self.assertTrue(last.exec("test ! -e attempt")["ok"])
                with self.assertRaises(RuntimeError), pool.acquire():
                    pass
                self.assertEqual(pool.available, 0)

    def test_concurrent_reset(self):
        with Box(checkpoints=True) as source, source.template() as seed, seed.sessions(2) as pool:
            barrier = threading.Barrier(2)
            def use(n):
                with pool.acquire(timeout=20) as child:
                    self.assertTrue(child.exec("test ! -e n")["ok"])
                    child.write("n", str(n))
                    barrier.wait(timeout=20)
                    self.assertEqual(child.read("n"), str(n))
                    return child.process.pid
            with ThreadPoolExecutor(max_workers=2) as threads:
                self.assertEqual(len(set(threads.map(use, range(16)))), 2)

    def test_disconnected_probe_and_unexpected_process_exit(self):
        previous = []
        def prepare(vm):
            previous.append(vm)
            return vm.write("probe", "changed")
        with Box(checkpoints=True) as source, source.template() as seed, seed.sessions(probe=prepare) as pool:
            with self.assertRaises((RuntimeError, BrokenPipeError, OSError, ToolError)):
                with pool.acquire() as child:
                    self.assertTrue(previous[0].closed)
                    self.assertTrue(child.exec("test ! -e probe")["ok"])
                    with self.assertRaises(RuntimeError):
                        previous[0].exec("touch stale")
                    pid = child.process.pid
                    child.process.kill()
                    child.process.wait(timeout=10)
            with pool.acquire(timeout=20) as fresh:
                self.assertNotEqual(fresh.process.pid, pid)
                self.assertTrue(fresh.exec("test ! -e stale -a ! -e probe")["ok"])
                self.assertEqual(len(previous), 2)

    @unittest.skipUnless(sys.platform == "linux" and (ROOT/"build/systems/alpine.ext4").exists(),
                         "requires a Linux host and make systems")
    def test_interactive_whole_system(self):
        from bloodbox import Volume

        disk = Volume.import_raw("session-"+uuid.uuid4().hex, ROOT/"build/systems/alpine.ext4")
        self.addCleanup(disk.delete)
        with System(disk, kernel=None, cpus=2, port="agent") as source:
            source.wait_agent()
            source.write("draft", "first")
            with source.template(storage="file") as seed, seed.sessions() as pool:
                with pool.acquire() as child:
                    self.assertIsInstance(child, System)
                    pid = child.process.pid
                    child.write("draft", "second")
                    self.assertTrue(child.shell("touch /root/candidate; sync")["ok"])
                    with child.fork(storage="file") as independent:
                        self.assertEqual(independent.read("draft"), "second")
                with pool.acquire() as child:
                    self.assertEqual(child.process.pid, pid)
                    self.assertEqual(child.read("draft"), "first")
                    self.assertTrue(child.shell("test ! -e /root/candidate")["ok"])

    @unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE"), "make dev-images")
    def test_connections_remain_revoked_after_slot_reuse(self):
        from test_portable_loopback import SERVER
        with Box("python", memory=256, checkpoints=True) as source, source.popen(SERVER):
            source.wait_port(7113)
            with source.template() as seed, seed.sessions() as pool:
                with pool.acquire() as session:
                    stale = session.connect(7113)
                    self.assertEqual(stale.readexactly(2), b"he")
                with pool.acquire() as session:
                    # Force a collision. connect() normally picks a random ID.
                    session.checked("connect", port=7113, connection=stale.id, timeout_ms=5000)
                    with session.connection(stale.id) as sock:
                        with self.assertRaisesRegex(RuntimeError, "checkout has ended"):
                            stale.sendall(b"bad")
                        sock.sendall(b"ok")
                        self.assertEqual(sock.readexactly(7), b"hellook")


class AsyncSessions(unittest.IsolatedAsyncioTestCase):
    async def test_async_probe_owns_no_later_lease(self):
        clients = []
        async def prepare(vm):
            clients.append(vm)
            return await vm.shell("echo changed >probe")
        async with AsyncBox(checkpoints=True) as vm, await vm.template() as seed:
            async with await seed.sessions(probe=prepare) as pool:
                async with pool.acquire() as child:
                    self.assertTrue(clients[0].closed)
                    await clients[0].abort()
                    self.assertTrue((await child.exec("test ! -e probe"))["ok"])

    async def test_cancelled_wait_and_revoked_abort(self):
        async with AsyncBox(checkpoints=True) as vm, await vm.template() as seed:
            async with await seed.sessions() as pool:
                async with pool.acquire() as first:
                    pid = first.pid
                    await first.write("x", b"one")
                    async def wait():
                        async with pool.acquire():
                            self.fail("unexpected checkout")
                    pending = asyncio.create_task(wait())
                    await asyncio.sleep(0)
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    with self.assertRaises(TimeoutError):
                        async with pool.acquire(timeout=0):
                            self.fail("admitted above capacity")
                self.assertTrue(first.closed)
                async with pool.acquire() as second:
                    self.assertEqual(pid, second.pid)
                    await first.abort()
                    with self.assertRaises(RuntimeError):
                        await first.write("x", b"stale")
                    self.assertTrue((await second.exec("test ! -e x"))["ok"])
                    await pool.close()
                    self.assertTrue((await second.exec("true"))["ok"])
                self.assertEqual(pool.available, 0)

    async def test_cancel_running_session_replaces_worker(self):
        async with AsyncBox(checkpoints=True) as vm, await vm.template() as seed:
            async with await seed.sessions(probe=None) as pool:
                started = asyncio.get_running_loop().create_future()
                async def use():
                    async with pool.acquire() as child:
                        await child.write("state", b"dirty")
                        started.set_result(child.pid)
                        await child.exec("sleep 30", timeout_ms=40000)
                active = asyncio.create_task(use())
                pid = await asyncio.wait_for(started, 20)
                await asyncio.sleep(0.05)
                active.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(active, 5)
                async with pool.acquire(timeout=20) as other:
                    self.assertNotEqual(other.pid, pid)
                    self.assertTrue((await other.exec("test ! -e state"))["ok"])
