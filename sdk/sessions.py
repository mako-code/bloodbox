"""Reusable interactive checkouts for a single trusted controller.

The worker keeps the only reference to its ordinary rollback point. Hand
out a fresh SDK object per checkout, including for every process, socket,
or other handle created through it. Revoke that object before rewinding.
"""
import asyncio
from contextlib import asynccontextmanager, contextmanager
import inspect

from bloodbox import Box, System
from sdk.asynchronous import AsyncBox, _blocking, _close
from sdk.pools import Pool, AsyncPool, _check, _join_cleanup


def _validate(source, size, probe):
    if type(size) is not int or not 1 <= size <= 256:
        raise ValueError("use between 1 and 256 workers")
    if (source.link_side and not source.allow_hosts) or (source.system and not source.service):
        raise ValueError("sessions require a ready agent and no private links")
    if probe is not None and not callable(probe) and not (isinstance(probe, str) and probe):
        raise TypeError("probe must be a non-empty command, a callback or None")


def _prepare(source, probe):
    vm = source._worker()
    try:
        info = vm.info()
        if info["state"] != "ready" or (vm.system and not info.get("port_connected")):
            raise ValueError("sessions require a ready agent without an active terminal")
        vm.mark()
        if isinstance(probe, str):
            vm.checked("exec", cmd=probe)
            vm.rewind()
        return vm
    except BaseException:
        vm.close()
        raise


class _Gate:
    """Test ownership *after* taking the normal reentrant transport lock."""

    def __init__(self, lock):
        self.lock = lock
        self.active = True

    def __enter__(self):
        self.lock.acquire()
        if not self.active:
            self.lock.release()
            raise RuntimeError("session checkout has ended")
        return self

    def __exit__(self, *_):
        self.lock.release()


class _Session:
    def __init__(self, owner):
        # Transport and immutable machine configuration belong to the
        # worker. Each view has its own flags, decision stack and lifetime.
        vars(self).update(vars(owner))
        self._lock = _Gate(owner._lock)
        self._managed_points = []
        self._runner = None

    @property
    def closed(self):
        return not self._lock.active or super().closed

    def call(self, op, **args):
        if op in {"mark", "rewind", "unmark", "stop", "boot", "restore", "power_cycle",
                  "park", "pause", "resume", "stage", "trace_finish", "tune"} or (
                op == "trial" and args.get("to_mark")):
            raise ValueError("the session pool owns the worker's lifecycle and mark")
        return super().call(op, **args)

    def batch(self, requests, *, atomic=False):
        # The pipe path queries its descriptor even before processing a batch.
        with self._lock:
            return super().batch(requests, atomic=atomic)

    def close(self):
        with self._lock.lock:
            if self._lock.active:
                try:
                    super().close()
                finally:
                    self._lock.active = False

    def _expire(self):
        with self._lock.lock:
            active = self._lock.active
            self._lock.active = False
            self.process = self._rpc = self._channel = self._mac_templates = None
            return active


class _BoxView(_Session, Box):
    pass


class _SystemView(_Session, System):
    pass


def _borrow(vm):
    return (_SystemView if vm.system else _BoxView)(vm)


def _reset(vm, view, clean):
    # No owner command can run until the view has finished its last I/O.
    # A transport exception, unbalanced savepoint or failed rewind retires
    # the worker. Never replay a caller's actions while replacing it.
    usable = view._expire()
    if not clean or not usable:
        return False
    vm.rewind()
    return True


class Sessions(Pool):
    """Bounded interactive sessions. Release waits for successful rollback."""

    def __init__(self, source, size, probe):
        _validate(source, size, probe)
        super().__init__(source, size, None, probe)

    def _prepare(self):
        vm = _prepare(self._source, self._probe)
        if callable(self._probe):
            try:
                view = _borrow(vm)
                try:
                    _check(self._probe(view))
                finally:
                    active = view._expire()
                if not active:
                    raise ValueError("the session probe closed its worker")
                vm.rewind()
            except BaseException:
                vm.close()
                raise
        return vm

    @contextmanager
    def acquire(self, timeout=None):
        future = self._take(timeout)
        clean = reused = False
        try:
            vm = future.result()
            view = _borrow(vm)
            try:
                yield view
                clean = True
            finally:
                reused = _reset(vm, view, clean)
        finally:
            if reused:
                self._completed(future)
            else:
                try:
                    self._discard(future)
                finally:
                    with self._condition:
                        if not self._closed:
                            self._submit()


class AsyncSessions(AsyncPool):
    """Async checkouts. Blocking on capacity consumes no worker thread."""

    def __init__(self, source, size, warmup, probe):
        _validate(source, size, probe)
        super().__init__(source, size, warmup, probe)

    async def _prepare(self):
        vm = await _blocking(_prepare, self._source._seed, self._probe, dispose=_close)
        worker = AsyncBox._adopt(vm)
        if callable(self._probe):
            try:
                view = _borrow(vm)
                client = AsyncBox._adopt(view)
                try:
                    result = self._probe(client)
                    _check(await result if inspect.isawaitable(result) else result)
                finally:
                    client.closed = True
                    client._vm = None
                    expired = asyncio.create_task(asyncio.to_thread(view._expire))
                    await _join_cleanup(expired)
                if not expired.result():
                    raise ValueError("the session probe closed its worker")
                await worker.rewind()
            except BaseException:
                await _join_cleanup(asyncio.create_task(worker.close()))
                raise
        return worker

    async def _return(self, task, worker, view, clean):
        reused = False
        try:
            if view is not None:
                reusable = await asyncio.to_thread(_reset, worker._vm, view, clean)
                if reusable and self._closing is None:
                    self._ready.append(task)
                    self._changed.set()
                    reused = True
        finally:
            if not reused:
                try:
                    if worker is not None:
                        await worker.close()
                finally:
                    if self._closing is None:
                        self._submit()

    @asynccontextmanager
    async def acquire(self, timeout=None):
        task = await self._take(timeout)
        worker = view = None
        clean = False
        try:
            worker = task.result()
            view = _borrow(worker._vm)
            client = AsyncBox._adopt(view)
            try:
                yield client
                clean = True
            finally:
                # Disconnect cancellation and abort() before this worker can
                # be checked out again, even if an old async handle survived.
                client.closed = True
                client._vm = None
        finally:
            await _join_cleanup(asyncio.create_task(self._return(task, worker, view, clean)))
