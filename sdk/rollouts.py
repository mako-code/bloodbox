"""Bounded evaluation on rewound microVMs within a single trust domain."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import itertools
import sys
import threading

from sdk.changes import ChangeSet

_LANGUAGES = {"exec", "javascript", "python", "shell", "steps"}


def _restored(result, language):
    return ("rewind_us" in result and
            (language != "steps" or result.get("rolled_back") is True))


def trial(vm, command, language, to_mark, options):
    """Run one command, interpreter cell or mixed group and return after rollback."""
    if language not in _LANGUAGES:
        raise ValueError("use exec, shell, python, javascript or steps")
    fields = {"limit", "base64", "timeout_ms", "capture"}
    if language == "steps":
        if (set(options) - (fields | {"stop_on_error"}) or
                any(type(options.get(k, True)) is not bool for k in ("base64", "stop_on_error"))):
            raise ValueError("unsupported steps trial options")
        if not to_mark:
            return vm.run_steps(command, dry_run=True, **options)
        if sys.platform == "darwin":
            # Only the lease owner may use the worker mark. A failed
            # rewind raises, so _lease retires the VM before another run.
            result = vm.run_steps(command, atomic=False, **options)
            if "results" not in result:
                from bloodbox import ToolError
                raise ToolError("steps trial", result)
            reset = vm.rewind()
            return dict(result, rolled_back=True, rewind_us=reset["elapsed_us"])
        from sdk.jobs import tool_steps
        return vm.call("trial", language=language, to_mark=True, steps=tool_steps(command), **options)
    if language == "exec":
        fields.update(("env", "cwd", "stdin"))
        if not (isinstance(command, str) or
                isinstance(command, (list, tuple)) and command and
                all(isinstance(part, str) for part in command)):
            raise ValueError("provide a shell script or argument list")
    elif not isinstance(command, str):
        raise ValueError("provide interpreter source as text")
    if set(options) - fields:
        raise ValueError("unsupported trial options")
    args = dict(options, language=language, to_mark=to_mark)
    if language == "exec":
        return vm._invoke("trial", command, args.pop("stdin", None), args)
    return vm.call("trial", source=command, **args)


@dataclass(frozen=True)
class Outcome:
    """Ordered replies and optional workspace contents captured before rollback."""
    replies: tuple[dict, ...]
    changes: ChangeSet | None
    rewind_us: int

    @property
    def ok(self):
        """Whether every reply succeeded."""
        return all(r["ok"] for r in self.replies)


class Rollouts:
    """A fixed-size set of private VMs reset after every evaluation.

    A worker belongs to a single trusted operator and workload. Use separate
    processes and fresh guests for different security domains. No controller
    is returned to the caller. A broken worker is discarded without replaying
    a command, and its replacement starts from the original sealed state.
    """

    def __init__(self, source, size, language, warmup, timeout_ms):
        if type(size) is not int or not 1 <= size <= 256:
            raise ValueError("use between 1 and 256 workers")
        if (source.system and not source.service) or (source.link_side and not source.allow_hosts):
            raise ValueError("rollouts require a ready agent and no private links")
        if language not in _LANGUAGES:
            raise ValueError("use exec, shell, python, javascript or steps")
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
            raise ValueError("use a timeout of 1-120000 ms")
        self.size = size
        self.language = language
        self._warmup = warmup
        self._timeout = timeout_ms
        self._gate = threading.Condition()
        self._close_lock = threading.Lock()
        self._closed = False
        self._cancelled = False
        self._busy = 0
        self._active = set()
        self._idle = deque()
        self._seed = source._duplicate()
        self._executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix="bloodbox-rollout")
        try:
            self._idle.extend([None] * size)
            # Prepare every worker once, even when the first launch completes
            # before all the remaining tasks are submitted.
            prepared = [self._executor.submit(self._initialize) for _ in range(size)]
            for task in prepared:
                task.result()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        with self._lease():
            pass

    def _prepare(self):
        vm = self._seed._worker()
        try:
            state = vm.info()
            if vm.system and (state.get("serial_port") != "agent" or not state["port_connected"]):
                raise ValueError("wait for the guest service before capturing the template")
            if state["state"] != "ready":
                raise ValueError("finish interactive work before preparing rollouts")
            vm.mark()
            if self._warmup is not None:
                r = trial(vm, self._warmup, self.language, True, {"timeout_ms": self._timeout})
                if not r["ok"] or not _restored(r, self.language):
                    from bloodbox import ToolError
                    raise ToolError("rollout warmup", r)
            return vm
        except BaseException:
            vm.close()
            raise

    @contextmanager
    def _lease(self):
        with self._gate:
            self._gate.wait_for(lambda: self._cancelled or self._idle)
            if self._cancelled:
                raise RuntimeError("rollouts closed")
            vm = self._idle.popleft()
            self._busy += 1
        clean = False
        try:
            if vm is None:
                vm = self._prepare()
            with self._gate:
                if self._cancelled:
                    raise RuntimeError("rollouts closed")
                self._active.add(vm)
            yield vm
            clean = True
        finally:
            with self._gate:
                self._active.discard(vm)
                discard = not clean or self._cancelled
            try:
                if discard and vm is not None:
                    vm.close()
            finally:
                with self._gate:
                    self._idle.append(None if discard else vm)
                    self._busy -= 1
                    self._gate.notify_all()

    def run(self, command, *, language=None, **options):
        """One command or mixed group, returned only after the worker completed rollback."""
        selected = self.language if language is None else language
        with self._lease() as vm:
            result = trial(vm, command, selected, True, {"timeout_ms": self._timeout, **options})
            if not _restored(result, selected):
                from bloodbox import ToolError
                raise ToolError("trial", result)
            return result

    def steps(self, requests, *, changes=False, **capture_options):
        """Run an ordered tool batch on one worker. All steps run, even after a guest error."""
        if type(changes) is not bool or (not changes and capture_options):
            raise ValueError("enable changes to capture a workspace")
        if changes and self._seed.system:
            raise ValueError("system disks have no immutable workspace overlay")
        if changes and sys.platform == "darwin":
            raise NotImplementedError("capturing workspace changes requires Linux")
        if not isinstance(requests, (list, tuple)) or not 1 <= len(requests) <= 256:
            raise ValueError("provide 1-256 batch requests")
        with self._lease() as vm:
            replies = vm.batch(requests)
            delta = vm.export_changes(**capture_options) if changes else None
            reset = vm.rewind()
            return Outcome(tuple(replies), delta, reset["elapsed_us"])

    def _ordered(self, function, items, options):
        if isinstance(items, (str, bytes)):
            raise ValueError("provide an iterable of evaluations")
        if self.size == 1:
            for item in items:
                yield function(item, **options)
            return
        pending = deque()
        it = iter(items)
        try:
            for item in itertools.islice(it, self.size * 2):
                pending.append(self._executor.submit(function, item, **options))
            for item in it:
                result = pending.popleft().result()
                pending.append(self._executor.submit(function, item, **options))
                yield result
            while pending:
                yield pending.popleft().result()
        finally:
            for task in pending:
                task.cancel()

    def imap(self, commands, **options):
        """Yield completed trials in input order with at most twice size queued."""
        return self._ordered(self.run, commands, options)

    def map(self, commands, **options):
        """Evaluate a list of commands and return the results in order."""
        return list(self.imap(commands, **options))

    def plans(self, batches, **options):
        """Evaluate several independent lists of tool calls, preserving input order."""
        return list(self._ordered(self.steps, batches, options))

    def abort(self):
        """Stop all in-flight calls. Close the group before releasing ownership."""
        with self._gate:
            self._cancelled = True
            for vm in self._active:
                with suppress(ProcessLookupError):
                    vm.process.kill()
            self._gate.notify_all()

    def close(self):
        """End all workers."""
        with self._close_lock:
            if self._closed:
                return
            self.abort()
            self._executor.shutdown(wait=True, cancel_futures=True)
            with self._gate:
                self._gate.wait_for(lambda: not self._busy)
                while self._idle:
                    vm = self._idle.pop()
                    if vm is not None:
                        vm.close()
            self._seed.close()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class AsyncRollouts:
    """Cancelling active work aborts the whole group, leaving the seed intact."""

    def __init__(self, group):
        self._group = group
        self.size = group.size
        self.language = group.language

    async def _invoke(self, function, *args, **kwargs):
        from sdk.asynchronous import _blocking, _finish
        try:
            return await _blocking(function, *args, cancel=self._group.abort, **kwargs)
        except asyncio.CancelledError:
            await _finish(asyncio.create_task(self.close()))
            raise

    async def run(self, command, **options):
        return await self._invoke(self._group.run, command, **options)

    async def steps(self, requests, **options):
        return await self._invoke(self._group.steps, requests, **options)

    async def map(self, commands, **options):
        return await self._invoke(self._group.map, commands, **options)

    async def plans(self, batches, **options):
        return await self._invoke(self._group.plans, batches, **options)

    async def close(self):
        from sdk.asynchronous import _blocking
        await _blocking(self._group.close)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
