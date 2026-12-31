"""Live guest processes. Pipe contents and process handles belong to the VM."""
from dataclasses import dataclass, replace
import secrets

from sdk.streams import binary, closing_handle, deadline, remaining, FRAME, MAX_ID


def process_id(value):
    if type(value) is not int or not 1 <= value <= MAX_ID:
        raise ValueError("use a positive 48-bit process ID")
    return value


@dataclass(frozen=True)
class ProcessChunk:
    """Bytes consumed by this call. A process can exit before both pipes reach EOF."""
    stdout: bytes = b""
    stderr: bytes = b""
    accepted: int = 0
    code: int | None = None
    paused: bool = False
    stdin_closed: bool = False
    stdout_eof: bool = False
    stderr_eof: bool = False
    output_pending: bool = False

    @property
    def running(self):
        """Whether the process is still there."""
        return self.code is None

    @property
    def returncode(self):
        """The exit status, or None while it runs."""
        return self.code

    @property
    def done(self):
        """Whether it has ended and both streams are read."""
        return not self.running and self.stdout_eof and self.stderr_eof


class ProcessTimeout(TimeoutError):
    """The handle remains usable. Resume with only the unaccepted input suffix."""
    def __init__(self, partial):
        super().__init__("guest process timed out")
        self.partial = partial
        self.accepted = partial.accepted


class ProcessLimit(BufferError):
    """The remaining bytes are still queued in the guest."""
    def __init__(self, partial):
        super().__init__("guest process exceeded the combined output limit")
        self.partial = partial
        self.accepted = partial.accepted


class ProcessPaused(RuntimeError):
    """Resume the process before waiting for completion."""
    def __init__(self, partial):
        super().__init__("guest process is paused")
        self.partial = partial
        self.accepted = partial.accepted


def _result(reply):
    if not reply["ok"]:
        from bloodbox import ToolError
        reply["stderr"] = reply["stderr"].decode("utf-8", "replace")
        raise ToolError("process_io", reply)
    return ProcessChunk(reply["stdout"] or b"", reply["stderr"] or b"",
                        reply["input_bytes"], None if reply["running"] else reply["code"],
                        reply["paused"], reply["stdin_closed"], reply["stdout_eof"],
                        reply["stderr_eof"], reply.get("output_pending", False))


class Process:
    """Snapshot-aware stdin, stdout and stderr. No host buffers or PID-based control."""

    def __init__(self, vm, process, slot=None):
        self.vm = vm
        self.id = process_id(process)
        self.slot = slot

    @classmethod
    def start(cls, vm, command, *, cwd="", env=None, slot=0):
        """Start a program. Box.popen() calls this."""
        if type(slot) is not int or not 0 <= slot <= 8:
            raise ValueError("choose a slot from 1 to 8, or 0 for automatic allocation")
        identifier = 1 + secrets.randbelow(MAX_ID)
        args = dict(process=identifier, slot=slot, cwd=cwd)
        if env is not None:
            args["env"] = env
        reply = vm._invoke("process_start", command, None, args)
        if not reply["ok"]:
            from bloodbox import ToolError
            raise ToolError("process_start", reply)
        return cls(vm, identifier, reply["slot"])

    def io(self, data=b"", *, wait_ms=25, limit=65536, shutdown=False, max_bytes=None, readline=False):
        """Exchange a prefix. shutdown applies only after the full input is accepted.

        limit bounds each output separately. max_bytes optionally limits their sum.
        With max_bytes=0, probe output_pending without consuming unread bytes.
        readline returns at most one LF-terminated stdout line or a prefix of
        up to 4096 bytes. No read-ahead. Stderr is independent.
        """
        data = binary(data)
        if (len(data) > FRAME or type(limit) is not int or not 1 <= limit <= FRAME or
                type(wait_ms) is not int or not 0 <= wait_ms <= 120000 or type(shutdown) is not bool):
            raise ValueError("use at most 256 KiB per pipe, 0-120000 ms and a boolean shutdown")
        if type(readline) is not bool:
            raise TypeError("readline must be a boolean")
        opts = dict(process=self.id, wait_ms=wait_ms, limit=limit, shutdown=shutdown)
        if readline:
            opts["readline"] = True
        if max_bytes is not None:
            if type(max_bytes) is not int or not 0 <= max_bytes <= 1 << 30:
                raise ValueError("use a combined byte limit from 0 to 1 GiB")
            opts["max_bytes"] = max_bytes
        reply = self.vm._bytes_call("process_io", data, **opts)
        chunk = _result(reply)
        self.slot = reply["slot"]
        return chunk

    def communicate(self, data=b"", *, timeout_ms=10000, max_bytes=8 << 20):
        """Pump all pipes, close stdin and collect bounded output until exit and EOF.

        Timeout, overflow and pause exceptions carry partial, a ProcessChunk.
        Reuse this handle, passing data[error.accepted:] for byte inputs.
        The process may close stdin early. Check accepted on success too.
        """
        data = binary(data)
        if type(max_bytes) is not int or not 0 <= max_bytes <= 1 << 30:
            raise ValueError("use a combined byte limit from 0 to 1 GiB")
        end = deadline(timeout_ms)
        out, err = bytearray(), bytearray()
        sent, stalled = 0, False
        part = ProcessChunk()

        def collected():
            return replace(part, stdout=bytes(out), stderr=bytes(err), accepted=sent)

        with self.vm._lock:
            while (ms := remaining(end)):
                block = b"" if part.stdin_closed else data[sent:sent+FRAME]
                final = part.stdin_closed or sent + len(block) == len(data)
                wait = ms if final else min(ms, 20 if stalled else 0)
                part = self.io(block, wait_ms=wait, limit=FRAME, shutdown=final,
                               max_bytes=max_bytes-len(out)-len(err))
                sent += part.accepted
                out += part.stdout
                err += part.stderr
                stalled = not (part.accepted or part.stdout or part.stderr)
                if part.output_pending:
                    raise ProcessLimit(collected())
                if part.paused:
                    raise ProcessPaused(collected())
                if part.done:
                    return collected()
        raise ProcessTimeout(collected())

    def signal(self, action, *, timeout_ms=5000):
        """Interrupt or terminate the root, or pause, resume or kill the tree."""
        deadline(timeout_ms)
        reply = self.vm.checked("process_signal", process=self.id, action=action, timeout_ms=timeout_ms)
        self.slot = reply["slot"]
        return _result(reply)

    def pause(self, *, timeout_ms=5000):
        """Stop the process tree until resume()."""
        return self.signal("pause", timeout_ms=timeout_ms)

    def resume(self):
        """Continue after pause()."""
        return self.signal("resume")

    def interrupt(self):
        """Send SIGINT."""
        return self.signal("interrupt")

    def terminate(self):
        """Send SIGTERM."""
        return self.signal("terminate")

    def kill(self):
        """Send SIGKILL to the process tree."""
        return self.signal("kill")

    def close(self):
        """End the process tree and free its slot."""
        if not self.vm.closed:
            self.vm.checked("process_close", process=self.id)

    def __enter__(self):
        return self

    def __exit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            self.close()


class AsyncProcess:
    """Async equivalent. Cancelling an active operation aborts the owning AsyncBox."""

    def __init__(self, owner, process, slot=None):
        self.vm = owner
        self.id = process_id(process)
        self.slot = slot

    async def _run(self, method, *args, **kwargs):
        self.slot, result = await self.vm._run("_process_call", self.id, method, *args, **kwargs)
        return result

    async def io(self, data=b"", **options):
        return await self._run("io", data, **options)

    async def communicate(self, data=b"", **options):
        return await self._run("communicate", data, **options)

    async def signal(self, action, **options):
        return await self._run("signal", action, **options)

    async def pause(self, **options):
        return await self.signal("pause", **options)

    async def resume(self):
        return await self.signal("resume")

    async def interrupt(self):
        return await self.signal("interrupt")

    async def terminate(self):
        return await self.signal("terminate")

    async def kill(self):
        return await self.signal("kill")

    async def close(self):
        if not self.vm.closed:
            await self.vm.checked("process_close", process=self.id)

    async def __aenter__(self):
        return self

    async def __aexit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            await self.close()
