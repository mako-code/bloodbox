"""Resumable loopback streams. All file descriptors and TCP state live in Linux."""
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import IncompleteRead
import math
import secrets
import time

FRAME = 1 << 18
MAX_ID = (1 << 48) - 1


@contextmanager
def closing_handle(exc):
    """Report cleanup errors without replacing a failed operation or cancellation."""
    try:
        yield
    except Exception as cleanup:
        if exc is None:
            raise
        if hasattr(exc, "add_note"):
            exc.add_note(f"Guest handle cleanup failed: {cleanup}")


def deadline(timeout_ms):
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000:
        raise ValueError("use a timeout of 1-120000 ms")
    return time.monotonic() + timeout_ms / 1000


def remaining(end):
    return min(120000, max(0, math.ceil((end - time.monotonic()) * 1000)))


def validate_id(connection):
    if type(connection) is not int or not 1 <= connection <= MAX_ID:
        raise ValueError("use a positive 48-bit connection ID")
    return connection


def binary(data):
    if isinstance(data, str):
        return data.encode()
    if not isinstance(data, bytes):
        raise TypeError("use bytes or text")
    return data


@dataclass(frozen=True)
class Transfer:
    """One bounded, full-duplex poll. Only the accepted prefix was sent."""
    data: bytes
    accepted: int
    read_eof: bool
    write_closed: bool


class StreamTimeout(TimeoutError):
    """Progress before timeout for a sendall, recv or readexactly operation."""
    def __init__(self, *, sent=0, partial=b""):
        super().__init__("guest stream timed out")
        self.sent = sent
        self.partial = partial


class Connection:
    """A handle by ID, with no prefetched bytes or hidden host socket."""

    def __init__(self, vm, connection):
        self.vm = vm
        self.id = validate_id(connection)

    @classmethod
    def connect(cls, vm, port, timeout_ms):
        """Open a connection. Box.connect() calls this."""
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("use a guest port from 1 to 65535")
        deadline(timeout_ms)
        obj = cls(vm, 1 + secrets.randbelow(MAX_ID))
        reply = vm.call("connect", port=port, connection=obj.id, timeout_ms=timeout_ms)
        if reply.get("timed_out"):
            raise TimeoutError("guest listener was not ready")
        if not reply["ok"]:
            from bloodbox import ToolError
            raise ToolError("connect", reply)
        return obj

    def io(self, data=b"", *, wait_ms=25, limit=65536, receive=True, shutdown=False):
        """Poll for reads and writes together. No data by wait_ms is a normal result."""
        payload = binary(data)
        if (len(payload) > FRAME or type(limit) is not int or not 1 <= limit <= FRAME or
                type(wait_ms) is not int or not 0 <= wait_ms <= 120000 or
                type(receive) is not bool or type(shutdown) is not bool):
            raise ValueError("use at most 256 KiB per direction, 0-120000 ms and boolean flags")
        r = self.vm._bytes_call("stream", payload, connection=self.id, wait_ms=wait_ms,
                                limit=limit, receive=receive, shutdown=shutdown)
        if not r["ok"]:
            from bloodbox import ToolError
            r["stderr"] = r["stderr"].decode("utf-8","replace")
            raise ToolError("stream", r)
        return Transfer(r["stdout"], r["input_bytes"],
                        r["read_eof"], r["write_closed"])

    def sendall(self, data, *, timeout_ms=10000):
        """Write without consuming response bytes. Use io for simultaneous large transfers."""
        payload = binary(data)
        end = deadline(timeout_ms)
        offset = 0
        with self.vm._lock:
            while offset < len(payload):
                ms = remaining(end)
                if not ms:
                    raise StreamTimeout(sent=offset)
                part = self.io(payload[offset:offset+FRAME], wait_ms=ms, receive=False)
                offset += part.accepted
        return offset

    def recv(self, size=65536, *, timeout_ms=10000):
        """Receive a prefix. Empty bytes mean EOF. An expired wait raises StreamTimeout."""
        end = deadline(timeout_ms)
        with self.vm._lock:
            while (ms := remaining(end)):
                part = self.io(wait_ms=ms, limit=size)
                if part.data or part.read_eof:
                    return part.data
        raise StreamTimeout()

    def readexactly(self, size, *, timeout_ms=10000):
        """Consume exactly size bytes without reading ahead across a VM checkpoint."""
        if type(size) is not int or not 0 <= size <= 64 << 20:
            raise ValueError("use a size from zero to 64 MiB")
        end = deadline(timeout_ms)
        out = bytearray()
        with self.vm._lock:
            while len(out) < size:
                ms = remaining(end)
                if not ms:
                    raise StreamTimeout(partial=bytes(out))
                part = self.io(wait_ms=ms, limit=min(FRAME, size-len(out)))
                out += part.data
                if part.read_eof and len(out) < size:
                    raise IncompleteRead(bytes(out),size-len(out))
        return bytes(out)

    def shutdown_write(self):
        """Close the sending side and keep reading."""
        return self.io(wait_ms=0, receive=False, shutdown=True)

    def close(self):
        """Close the connection in the guest."""
        # Idempotent in the guest. The handle can become live again if
        # its VM rewinds to a point where the same connection was open.
        if not self.vm.closed:
            self.vm.checked("disconnect", connection=self.id)

    def __enter__(self):
        return self

    def __exit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            self.close()


class AsyncConnection:
    """Async equivalent. In-flight cancellation follows the owning AsyncBox."""
    def __init__(self, owner, connection):
        self.vm = owner
        self.id = validate_id(connection)

    def _run(self, method, *args, **kwargs):
        return self.vm._run("_connection_call", self.id, method, *args, **kwargs)

    async def io(self, data=b"", **options):
        return await self._run("io", data, **options)

    async def sendall(self, data, **options):
        return await self._run("sendall", data, **options)

    async def recv(self, size=65536, **options):
        return await self._run("recv", size, **options)

    async def readexactly(self, size, **options):
        return await self._run("readexactly", size, **options)

    async def shutdown_write(self):
        return await self._run("shutdown_write")

    async def close(self):
        if not self.vm.closed:
            await self._run("close")

    async def __aenter__(self):
        return self

    async def __aexit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            await self.close()
