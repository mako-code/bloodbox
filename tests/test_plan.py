"""Profile a real workload without ever changing the original sealed checkpoint."""
import asyncio
import fcntl
import os
import unittest
import uuid

from bloodbox import Box, AsyncBox, System, ROOT, Link, Volume, ToolError


def tag():
    return "plan-"+uuid.uuid4().hex


class WorkloadPlan(unittest.TestCase):
    def test_independent_lifetime_and_retrain(self):
        def exercise(vm):
            self.assertEqual(vm.info()["hint_pages"],0)
            vm.write_many({"script":"echo training","text":"absent"})
            vm.checked("exec",cmd="sh script >output")
            self.assertEqual(vm.read("output"),"training\n")
        with Box() as vm:
            vm.write("text","stable")
            with vm.template(warmup="cat text") as seed:
                with seed.trained(exercise,precise=False) as one:
                    self.assertTrue(1<=one.trained_pages<=8191)
                    self.assertEqual(os.fstat(one._file.fileno()).st_ino,os.fstat(seed._file.fileno()).st_ino)
                    self.assertTrue(fcntl.fcntl(one._plan.fileno(),fcntl.F_GET_SEALS)&fcntl.F_SEAL_WRITE)
                    use=one.trained(exercise)
                    self.addCleanup(use.close)
                with seed.branch() as another:
                    self.assertEqual(another.read("text"),"stable")
                    another.checked("exec",cmd="test ! -f output")
            self.assertEqual(vm.read("text"),"stable")
        with use.branch() as vm:
            self.assertEqual(vm.read("text"),"stable")
            meta = vm.info()
            if meta["prefetch"]:
                self.assertEqual(meta["hint_pages"],use.trained_pages)
            vm.checked("exec",cmd="test ! -e script")
            vm.write("text","after")
            vm.rewind()
            self.assertEqual(vm.read("text"),"stable")
            name=tag()
            vm.snapshot(name)
            try:
                vm.restore(name)
                self.assertEqual(vm.info()["hint_pages"],0)
            finally:
                vm.delete(name)
        with use.rollouts(2) as workers:
            for reply in workers.map(["cat text"]*6):
                self.assertEqual(reply["stdout"],"stable")
        with use.pool(2) as pool, pool.acquire(timeout=10) as child:
            self.assertEqual(child.read("text"),"stable")
            if child.info()["prefetch"]:
                self.assertEqual(child.info()["hint_pages"],use.trained_pages)

    def test_rejection_and_cleanup(self):
        def failed(trial):
            trial.write("x","failed")
            raise KeyError("workload failed")
        def changed(trial):
            trial.stop()
            trial.boot()
        with Box() as vm, vm.template() as seed:
            before=len(os.listdir("/proc/self/fd"))
            for exercise,error in ((failed,KeyError),(changed,ToolError),
                                   (lambda box: box.exec("exit 12"),ValueError),(lambda box:False,ValueError)):
                with self.assertRaises(error):
                    seed.trained(exercise)
                self.assertEqual(before,len(os.listdir("/proc/self/fd")))
            with seed.branch() as child:
                child.checked("exec",cmd="test ! -f x")
        with Box(prefetch=False) as vm, vm.template() as seed:
            with self.assertRaises(ValueError):
                seed.trained(lambda b:b.read("x"))

    @unittest.skipUnless((ROOT/"build/vmlinux-link").exists(),"make link")
    def test_no_external_side_effects(self):
        with Link() as pair, Box(link=pair.left) as vm, vm.template() as seed:
            with self.assertRaises(ValueError):
                seed.trained(lambda b: self.fail("callback must never start"))

    @unittest.skipUnless((ROOT/"build/systems/alpine.ext4").exists(),"make systems")
    def test_serial(self):
        root=Volume.import_raw(tag(),ROOT/"build/systems/alpine.ext4")
        self.addCleanup(root.delete)
        with System(root,kernel=None) as vm:
            vm.expect(b"bb# ",timeout_ms=20000)
            self.assertTrue(vm.shell("echo existing >/value")["ok"])
            with vm.template() as seed, seed.trained(lambda b:b.shell("rm /value; echo hi")) as fast:
                with fast.branch() as child:
                    if child.info()["prefetch"]:
                        self.assertEqual(child.info()["hint_pages"],fast.trained_pages)
                    self.assertEqual(child.shell("cat /value")["stdout"].strip(),"existing")
                    self.assertNotEqual(vm.info()["generation_id"],child.info()["generation_id"])
            self.assertEqual(vm.shell("cat /value")["stdout"].strip(),"existing")


class AsyncPlan(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_and_branch(self):
        started=asyncio.Event()
        async def hold(child):
            started.set()
            await child.exec("sleep 30",timeout_ms=40000)
        async def success(child):
            return await child.exec("echo changed >x; test -s x")
        async with AsyncBox() as vm:
            await vm.write("x","unchanged")
            async with await vm.template() as seed:
                task=asyncio.create_task(seed.trained(hold))
                await asyncio.wait_for(started.wait(),5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                async with await seed.trained(success) as fast:
                    self.assertGreater(fast.trained_pages,0)
                    results=await fast.map(range(6),lambda child,_:child.read("x"),concurrency=2)
                    self.assertEqual(results,["unchanged"]*6)
