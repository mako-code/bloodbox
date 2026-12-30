"""asyncio control for isolated branches using the same controller as Box."""
import asyncio
from contextlib import asynccontextmanager, suppress

from sdk.streams import closing_handle


async def _finish(task):
    """Retain ownership through repeated cancellations while an operation unwinds."""
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    return task.result()


async def _blocking(function, *args, dispose=None, cancel=None, **options):
    work = asyncio.create_task(asyncio.to_thread(function, *args, **options))
    try:
        # wait() keeps the worker independent of cancellation without a
        # discarded shield future reporting an expected transport shutdown.
        await asyncio.wait((work,))
        return work.result()
    except asyncio.CancelledError:
        if cancel is not None:
            cancel()
        # A thread can still hand us an open process or descriptor after
        # cancellation. Wait for it and consume or dispose of its result.
        with suppress(Exception, asyncio.CancelledError):
            result = await _finish(work)
            if dispose is not None:
                await _finish(asyncio.create_task(asyncio.to_thread(dispose, result)))
        raise


def _close(value):
    value.close()


class AsyncBox:
    """One serialized session. Independent VMs can run in parallel on a single event loop.

    Cancelling a queued operation leaves the active request alone. Cancelling an
    in-flight request ends this VM, including other operations queued on it.
    Use timeout_ms for a recoverable deadline on an individual tool.
    """

    def __init__(self, image="alpine", **options):
        self.image = image
        self._options = options
        self._vm = None
        self._gate = asyncio.Lock()
        self._owner = None
        self.closed = False

    @classmethod
    def _adopt(cls, guest):
        child = AsyncSystem(guest.volume) if guest.system else cls(guest.image)
        child._vm = guest
        return child

    @classmethod
    async def open(cls, image="alpine", **options):
        vm = cls(image, **options)
        await vm.__aenter__()
        return vm

    @property
    def pid(self):
        return None if self._vm is None else self._vm.process.pid

    @asynccontextmanager
    async def _locked(self):
        if self._owner is asyncio.current_task():
            yield
        else:
            async with self._gate:
                yield

    async def _ensure(self):
        if self.closed:
            raise RuntimeError("bloodbox closed")
        if self._vm is None:
            from bloodbox import Box, System
            factory = System if isinstance(self, AsyncSystem) else Box
            self._vm = await _blocking(factory, self.image, dispose=_close, **self._options)
        return self._vm

    def _kill(self):
        self.closed = True
        if self._vm is not None:
            with suppress(ProcessLookupError):
                self._vm.process.kill()

    async def _run(self, method, *args, _dispose=None, **options):
        async with self._locked():
            vm = await self._ensure()
            try:
                return await _blocking(getattr(vm, method), *args, dispose=_dispose,
                                       cancel=self._kill, **options)
            except asyncio.CancelledError:
                with suppress(Exception):
                    await _finish(asyncio.create_task(asyncio.to_thread(vm.close)))
                raise

    async def call(self, op, **args):
        return await self._run("call", op, **args)

    async def checked(self, op, **args):
        return await self._run("checked", op, **args)

    async def batch(self, requests, *, atomic=False):
        return await self._run("batch", requests, atomic=atomic)

    async def exec(self, cmd=None, **options):
        return await self._run("exec", cmd, **options)

    async def exec_many(self, commands, **options):
        return await self._run("exec_many", commands, **options)

    async def run_steps(self, steps, **options):
        return await self._run("run_steps", steps, **options)

    async def exec_bytes(self, cmd, **options):
        return await self._run("exec_bytes", cmd, **options)

    async def python(self, source, **options):
        return await self._run("python", source, **options)

    async def javascript(self, source, **options):
        return await self._run("javascript", source, **options)

    async def shell(self, source, **options):
        return await self._run("shell", source, **options)

    async def trial(self, command, **options):
        return await self._run("trial", command, **options)

    async def cell_close(self):
        return await self._run("cell_close")

    async def write(self, path, data):
        return await self._run("write", path, data)

    async def write_many(self, files, **options):
        return await self._run("write_many", files, **options)

    async def apply(self, actions, **options):
        return await self._run("apply", actions, **options)

    async def read(self, path, **options):
        return await self._run("read", path, **options)

    async def read_many(self, paths, **options):
        return await self._run("read_many", paths, **options)

    async def original(self, path, **options):
        return await self._run("original", path, **options)

    async def readlink(self, path, **options):
        return await self._run("readlink", path, **options)

    async def changes(self, glob="*", **options):
        return await self._run("changes", glob, **options)

    async def export_changes(self, **options):
        return await self._run("export_changes", **options)

    async def diff(self, **options):
        return await self._run("diff", **options)

    async def network_log(self):
        return await self._run("network_log")

    async def edit(self, path, old, new):
        return await self._run("edit", path, old, new)

    async def patch(self, edits, **options):
        return await self._run("patch", edits, **options)

    async def search(self, query, **options):
        return await self._run("search", query, **options)

    async def find(self, glob="*", **options):
        return await self._run("find", glob, **options)

    async def get(self, path, **options):
        return await self._run("get", path, **options)

    async def put(self, path, data, **options):
        return await self._run("put", path, data, **options)

    async def open_artifact(self, path, **options):
        """Return a sealed binary file. Close it with a normal with block."""
        return await self._run("open_artifact", path, _dispose=_close, **options)

    async def put_artifact(self, path, artifact, **options):
        return await self._run("put_artifact", path, artifact, **options)

    async def parallel(self, commands, **options):
        return await self._run("parallel", commands, **options)

    async def start_job(self, cmd, **options):
        handle = await self._run("start_job", cmd, **options)
        return AsyncJob(self, handle.slot)

    def job(self, slot=1):
        return AsyncJob(self, slot)

    async def jobs(self):
        return await self._run("jobs")

    async def popen(self, command, **options):
        from sdk.processes import AsyncProcess
        h = await self._run("popen", command, **options)
        return AsyncProcess(self, h.id, h.slot)

    async def processes(self):
        return await self._run("processes")

    def attach_process(self, process):
        from sdk.processes import AsyncProcess
        return AsyncProcess(self, process)

    async def lsp(self, command, **options):
        from sdk.lsp import AsyncLanguageServer
        server = await self._run("lsp", command, _dispose=_close, **options)
        return AsyncLanguageServer(self, server)

    async def attach_lsp(self, process, **options):
        from sdk.lsp import AsyncLanguageServer
        return AsyncLanguageServer(self, await self._run("attach_lsp", process, **options))

    async def term_open(self, cmd=("/bin/sh", "-i"), **options):
        return await self._run("term_open", cmd, **options)

    async def term_io(self, data=None, **options):
        return await self._run("term_io", data, **options)

    async def term_close(self):
        return await self._run("term_close")

    async def connect(self, port, **options):
        stream = await self._run("connect", port, **options)
        return self.connection(stream.id)

    def connection(self, connection):
        from sdk.streams import AsyncConnection
        return AsyncConnection(self, connection)

    async def connections(self):
        return await self._run("connections")

    async def http(self, port, path="/", **options):
        return await self._run("http", port, path, **options)

    async def tcp(self, port, data=b"", **options):
        return await self._run("tcp", port, data, **options)

    async def tcp_bytes(self, port, data=b"", **options):
        return await self._run("tcp_bytes", port, data, **options)

    async def wait_port(self, port, **options):
        return await self._run("wait_port", port, **options)

    async def info(self):
        return await self._run("info")

    async def metrics(self):
        return await self._run("metrics")

    async def advance(self, milliseconds):
        return await self._run("advance", milliseconds)

    async def balloon(self, target_mib, *, wait_ms=0):
        return await self._run("balloon", target_mib, wait_ms=wait_ms)

    @asynccontextmanager
    async def keep_running(self, *, slice_ms=10):
        runner = await self._run("keep_running", slice_ms=slice_ms)
        await _blocking(runner.__enter__, dispose=_close)
        try:
            yield runner
        except BaseException as exc:
            await _blocking(runner.__exit__, type(exc), exc, exc.__traceback__)
            raise
        else:
            await _blocking(runner.close)

    async def pause(self):
        return await self._run("pause")

    async def resume(self):
        return await self._run("resume")

    async def stop(self):
        return await self._run("stop")

    async def boot(self):
        return await self._run("boot")

    async def snapshots(self):
        return await self._run("snapshots")

    async def populate_memory(self, mib, *, offset_mib=0, workers=4):
        return await self._run("populate_memory", mib, offset_mib=offset_mib, workers=workers)

    async def prefetch_memory(self, max_mib=65536, *, workers=2, resident_only=False):
        return await self._run("prefetch_memory", max_mib, workers=workers, resident_only=resident_only)

    async def prepare_writes(self, max_mib, *, workers=4, resident_only=True):
        return await self._run("prepare_writes", max_mib, workers=workers, resident_only=resident_only)

    async def trim(self, **options):
        return await self._run("trim", **options)

    async def mark(self):
        return await self._run("mark")

    async def rewind(self):
        return await self._run("rewind")

    async def unmark(self):
        return await self._run("unmark")

    async def create_savepoint(self):
        return await self._run("create_savepoint")

    async def rollback(self, ticket):
        return await self._run("rollback", ticket)

    async def release(self, ticket):
        return await self._run("release", ticket)

    @asynccontextmanager
    async def savepoint(self):
        """Nest speculative changes without letting other tasks join the transaction."""
        from bloodbox import Attempt
        async with self._locked():
            previous = self._owner
            self._owner = asyncio.current_task()
            try:
                decision = Attempt()
                ticket = await self._run("_enter_point")
                keep = False
                try:
                    yield decision
                    keep = decision._commit
                finally:
                    if not self.closed:
                        try:
                            await self._run("_leave_point", ticket, keep)
                        except BaseException:
                            await self.close()
                            raise
            finally:
                self._owner = previous

    @asynccontextmanager
    async def attempt(self):
        """One speculative transaction. Only the owning task may act until exit."""
        from bloodbox import Attempt
        async with self._locked():
            if self._owner is not None:
                raise ValueError("nested attempts are not supported")
            self._owner = asyncio.current_task()
            try:
                await self.mark()
                self._vm._attempt_active = True
                keep = False
                try:
                    ticket = Attempt()
                    yield ticket
                    keep = ticket._commit
                finally:
                    self._vm._attempt_active = False
                    if not self.closed:
                        try:
                            if not keep:
                                await self.rewind()
                            await self.unmark()
                        except BaseException:
                            await self.close()
                            raise
            finally:
                self._owner = None

    async def snapshot(self, name, **options):
        return await self._run("snapshot", name, **options)

    async def begin_snapshot(self, name, **options):
        """Await the capture. Await the returned handle separately for durability."""
        return await self._run("begin_snapshot", name, **options)

    async def park(self, name, **options):
        return await self._run("park", name, **options)

    async def save_volume(self, name):
        return await self._run("save_volume", name)

    async def restore(self, name):
        return await self._run("restore", name)

    async def delete(self, name):
        return await self._run("delete", name)

    async def template(self, **options):
        return AsyncTemplate(await self._run("template", _dispose=_close, **options))

    async def seal_template(self):
        return AsyncTemplate(await self._run("seal_template", _dispose=_close))

    async def fork(self, *, storage=None):
        return self._adopt(await self._run("fork", storage=storage, _dispose=_close))

    async def abort(self):
        """Immediately terminate this VM and drain the controller."""
        self._kill()
        await self.close()

    async def close(self):
        async with self._locked():
            self.closed = True
            if self._vm is not None:
                await _blocking(self._vm.close)

    async def __aenter__(self):
        try:
            await self.info()
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *_):
        await self.close()


class AsyncJob:
    """An asyncio handle to one numbered service slot."""

    def __init__(self, owner, slot):
        if type(slot) is not int or not 1 <= slot <= 8:
            raise ValueError("use a service slot 1-8")
        self.owner = owner
        self.slot = slot
        self.closed = False

    async def poll(self, *, wait_ms=0, limit=16384, base64=False):
        if self.closed:
            raise ValueError("closed job handle")
        return await self.owner.call("job_poll", slot=self.slot, wait_ms=wait_ms, limit=limit,
                                     base64=base64)

    async def wait(self, timeout_ms=10000, **options):
        result = await self.poll(wait_ms=timeout_ms, **options)
        if result.get("running"):
            raise TimeoutError(f"job {self.slot} still running")
        return result

    async def pause(self, *, timeout_ms=5000):
        if self.closed:
            raise ValueError("closed job handle")
        return await self.owner.checked("job_pause", slot=self.slot, timeout_ms=timeout_ms)

    async def resume(self):
        if self.closed:
            raise ValueError("closed job handle")
        return await self.owner.checked("job_resume", slot=self.slot)

    async def stop(self, *, limit=16384, base64=False):
        if self.closed or self.owner.closed:
            self.closed = True
            return
        result = await self.owner.call("job_stop", slot=self.slot, limit=limit, base64=base64)
        if result.get("running") is False:
            self.closed = True
        return result

    async def __aenter__(self):
        return self

    async def __aexit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            await self.stop()


class AsyncSystem(AsyncBox):
    """Async serial control of a full Linux guest."""

    def __init__(self, disk, **options):
        super().__init__(disk, **options)

    @classmethod
    async def open(cls, disk, **options):
        return await super().open(disk, **options)

    async def console(self, data=b"", **options):
        return await self._run("console", data, **options)

    async def port_io(self, data=b"", **options):
        return await self._run("port_io", data, **options)

    async def port_expect(self, marker, **options):
        return await self._run("port_expect", marker, **options)

    async def wait_agent(self, **options):
        return await self._run("wait_agent", **options)

    async def agent_shell(self, source, **options):
        return await self._run("agent_shell", source, **options)

    async def expect(self, marker, **options):
        return await self._run("expect", marker, **options)

    async def wait_halt(self, data=b"", **options):
        return await self._run("wait_halt", data, **options)

    async def power_cycle(self, *, force=False):
        return await self._run("power_cycle", force=force)

    async def shell(self, command, **options):
        return await self._run("shell", command, **options)

    async def save_disk(self, name, *, index=0):
        return await self._run("save_disk", name, index=index)


class AsyncTemplate:
    """Reusable template. Every branch is disposable and runs in its own VM."""

    def __init__(self, seed):
        self._seed = seed

    @property
    def storage(self):
        return self._seed.storage

    async def branch(self, *, copy_disk=False, link=None):
        return AsyncBox._adopt(await _blocking(self._seed.branch, copy_disk=copy_disk, link=link,
                                              dispose=_close))

    @property
    def trained_pages(self):
        return self._seed.trained_pages

    async def trained(self, exercise, *, precise=True):
        """Await a trusted callback on a private VM, then seal its page hints."""
        if type(precise) is not bool:
            raise ValueError("precise must be a boolean")
        seed = self._seed._duplicate(hints=False)
        try:
            vm = await _blocking(seed._branch, trace=precise, dispose=_close)
            async with AsyncBox._adopt(vm) as trial:
                result = await exercise(trial)
                await _blocking(seed._capture, vm, result)
            return AsyncTemplate(seed)
        except BaseException:
            seed.close()
            raise

    async def rollouts(self, size=1, **options):
        from sdk.rollouts import AsyncRollouts
        return AsyncRollouts(await _blocking(self._seed.rollouts, size, dispose=_close, **options))

    async def sessions(self, size=1, *, probe=":"):
        """Prepare interactive workers for repeated use within one trust domain."""
        from sdk.sessions import AsyncSessions
        return await AsyncSessions.open(self._seed, size, None, probe)

    async def pool(self, size, *, warmup=":", probe=None):
        """Return a full pool of single-use VMs. An async probe runs before rewind."""
        from sdk.pools import AsyncPool
        return await AsyncPool.open(self._seed, size, warmup, probe)

    async def map(self, items, run, *, concurrency=4):
        """Apply await run(branch, item) with bounded fan-out. Results preserve input order.

        If a callback raises, cancel running siblings and close every active VM.
        """
        if type(concurrency) is not int or not 1 <= concurrency <= 256:
            raise ValueError("concurrency must be an integer from 1 to 256")
        pending = iter(items)
        results = []

        async def worker():
            for item in pending:
                index = len(results)
                results.append(None)
                async with await self.branch() as child:
                    results[index] = await run(child, item)

        tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await _finish(asyncio.gather(*tasks, return_exceptions=True))
            raise
        return results

    async def close(self):
        await _blocking(self._seed.close)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
