"""Preboot single-use branches. A lease is never returned to a ready queue."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager, suppress
import inspect
import os
import threading

from sdk.asynchronous import AsyncTemplate, _finish


def _validate(source, size, warmup, probe):
    if type(size) is not int or size <= 0:
        raise ValueError("pool size must be a positive integer")
    if warmup is not None and not isinstance(warmup, str):
        raise TypeError("warmup must be a command or None")
    if probe is not None and not callable(probe) and not (isinstance(probe, str) and probe):
        raise TypeError("probe must be a non-empty command or a callback")
    if source.system and not source.service:
        if warmup not in (None, ":") or isinstance(probe, str):
            raise ValueError("a system without a ready service requires a callback probe and no command")
        return None
    return warmup


@contextmanager
def _probe_guard(vm):
    # The unleased VM is ours alone. Do not allow the callback to replace
    # the seed, promote its speculative changes or consume the rollback.
    vm._attempt_active = vm._probing = True
    try:
        yield
    finally:
        vm._attempt_active = vm._probing = False


def _check(result):
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("use AsyncTemplate.pool for an async probe")
    if result is False or (isinstance(result, dict) and result.get("ok") is False):
        raise ValueError("pool probe failed")


class Pool:
    """Bounded single-use VMs. A spent VM is destroyed before replacement."""

    def __init__(self, source, size, warmup=":", probe=None):
        from concurrent.futures import ThreadPoolExecutor
        self._warmup = _validate(source, size, warmup, probe)
        self._probe = probe
        self.size = size
        self._workers = ThreadPoolExecutor(max_workers=min(size, os.cpu_count() or 1))
        self._condition = threading.Condition()
        self._ready = deque()
        self._closed = False
        self._source = source._duplicate()
        try:
            with self._condition:
                for _ in range(size):
                    self._submit()
                self._condition.wait_for(lambda: len(self._ready) == size)
                for future in self._ready:
                    future.result()
        except BaseException:
            self.close()
            raise

    @property
    def available(self):
        """Current ready count, excluding pending and failed preparations."""
        with self._condition:
            return 0 if self._closed else sum(f.exception() is None for f in self._ready)

    def _prepare(self):
        vm = self._source.branch()
        try:
            if self._probe is not None:
                with _probe_guard(vm):
                    _check(vm.checked("exec", cmd=self._probe) if isinstance(self._probe, str)
                           else self._probe(vm))
                vm.rewind()
            if self._warmup:
                vm.checked("exec", cmd=self._warmup)
            return vm
        except BaseException:
            vm.close()
            raise

    def _submit(self):
        self._workers.submit(self._prepare).add_done_callback(self._completed)

    def _completed(self, future):
        with self._condition:
            if not self._closed:
                self._ready.append(future)
                self._condition.notify()
                return
        self._discard(future)

    @staticmethod
    def _discard(future):
        if not future.cancelled() and future.exception() is None:
            future.result().close()

    def _take(self, timeout):
        with self._condition:
            if not self._condition.wait_for(lambda: self._closed or self._ready, timeout):
                raise TimeoutError("no prepared VM available")
            if self._closed:
                raise RuntimeError("pool closed")
            return self._ready.popleft()

    @contextmanager
    def acquire(self, timeout=None):
        """Wait for a ready branch, then destroy it on exit, even on failure."""
        future = self._take(timeout)
        try:
            with future.result() as vm:
                yield vm
        finally:
            with self._condition:
                if not self._closed:
                    self._submit()

    def close(self):
        """Stop preparing VMs. One in use stays valid until its block ends."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        self._workers.shutdown(wait=True, cancel_futures=True)
        while self._ready:
            self._discard(self._ready.popleft())
        self._source.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


async def _join_cleanup(work):
    """Allow repeated cancellation without abandoning a live VM."""
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        with suppress(Exception, asyncio.CancelledError):
            await _finish(work)
        raise


class AsyncPool:
    """Single-use leases. Waiting for capacity never occupies an executor thread."""

    def __init__(self, source, size, warmup, probe):
        self._warmup = _validate(source, size, warmup, probe)
        self._probe = probe
        self.size = size
        self._source = AsyncTemplate(source._duplicate())
        self._ready = deque()
        self._changed = asyncio.Event()
        self._pending = set()
        self._closing = None

    @classmethod
    async def open(cls, source, size, warmup, probe):
        pool = cls(source, size, warmup, probe)
        try:
            workers = [pool._submit() for _ in range(size)]
            # Keep ownership of pending work if the caller is cancelled.
            finished, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_EXCEPTION)
            for task in finished:
                task.result()
            return pool
        except BaseException:
            await pool.close()
            raise

    @property
    def available(self):
        if self._closing is not None:
            return 0
        return sum(not t.cancelled() and t.exception() is None for t in self._ready)

    async def _prepare(self):
        vm = await self._source.branch()
        try:
            if self._probe is not None:
                with _probe_guard(vm._vm):
                    if isinstance(self._probe, str):
                        await vm.checked("exec", cmd=self._probe)
                    else:
                        result = self._probe(vm)
                        _check(await result if inspect.isawaitable(result) else result)
                await vm.rewind()
            if self._warmup:
                await vm.checked("exec", cmd=self._warmup)
            return vm
        except BaseException:
            await _join_cleanup(asyncio.create_task(vm.close()))
            raise

    def _submit(self):
        task = asyncio.create_task(self._prepare())
        self._pending.add(task)
        task.add_done_callback(self._completed)
        return task

    def _completed(self, task):
        self._pending.remove(task)
        self._ready.append(task)
        self._changed.set()

    async def _take(self, timeout):
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while self._closing is None:
            if self._ready:
                return self._ready.popleft()
            self._changed.clear()
            if deadline is None:
                await self._changed.wait()
            else:
                try:
                    # Only wait on the notification. A timeout or cancellation
                    # can never consume a lease before the caller owns it.
                    await asyncio.wait_for(self._changed.wait(), deadline - loop.time())
                except asyncio.TimeoutError:
                    raise TimeoutError("no prepared VM available") from None
        raise RuntimeError("pool closed")

    @asynccontextmanager
    async def acquire(self, timeout=None):
        """Bound the wait for a ready branch, then destroy it on exit."""
        task = await self._take(timeout)
        try:
            vm = task.result()
            try:
                yield vm
            finally:
                await _join_cleanup(asyncio.create_task(vm.close()))
        finally:
            if self._closing is None:
                self._submit()

    async def _drain(self):
        pending = list(self._pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        guests = []
        while self._ready:
            task = self._ready.popleft()
            if not task.cancelled() and task.exception() is None:
                guests.append(task.result())
        try:
            await asyncio.gather(*(vm.close() for vm in guests))
        finally:
            await self._source.close()

    async def close(self):
        """Stop refilling, release idle guests, and wake all blocked callers.

        Outstanding leases remain valid until their own context exits.
        """
        if self._closing is None:
            self._closing = asyncio.create_task(self._drain())
            self._changed.set()
        await _join_cleanup(self._closing)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
