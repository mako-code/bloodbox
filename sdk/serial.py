"""Bounded COM1 or Virtio console I/O for guests that own PID 1."""
import base64
import math
import secrets
import shlex
import time
from typing import NamedTuple


class Console(NamedTuple):
    """Output and number of input bytes accepted by the device."""
    data: bytes
    accepted: int
    running: bool


class PortIO(NamedTuple):
    """Raw bytes, accepted input count, machine status and serial channel state."""
    data: bytes
    accepted: int
    running: bool
    connected: bool
    console_full: bool


class Halt(NamedTuple):
    """Guest halt reason, serial transcript and number of input bytes accepted."""
    reason: str
    data: bytes
    accepted: int


class Serial:
    """The console, the binary port and the power control of a System."""

    def wait_agent(self, *, timeout_ms=120000, poll_ms=50, max_bytes=1 << 20):
        """Run until the optional service opens its port and completes the handshake.

        Return the consumed serial transcript, bounded by max_bytes. Send
        no terminal input. A timeout does not retry or start any tool.
        """
        if (type(timeout_ms) is not int or timeout_ms <= 0 or type(poll_ms) is not int
                or not 1 <= poll_ms <= 120000 or type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("use positive integer budgets with poll_ms up to 120000")
        end = time.monotonic() + timeout_ms / 1000
        output = bytearray()
        while True:
            info = self.info()
            if info.get("serial_port") != "agent":
                raise ValueError("attach port='agent' to an image with the guest service")
            if info["port_connected"]:
                return bytes(output)
            if info["state"] != "ready":
                raise RuntimeError(f"system is {info['state']} while waiting for the agent")
            left = math.ceil((end - time.monotonic()) * 1000)
            if left <= 0:
                raise TimeoutError(f"agent handshake deadline exceeded, last output {bytes(output[-512:])!r}")
            if len(output) >= max_bytes:
                raise BufferError("agent boot transcript exceeds max_bytes")
            part = self.console(wait_ms=min(left, poll_ms), limit=min(max_bytes - len(output), 16384))
            output.extend(part.data)

    def port_io(self, data=b"", *, wait_ms=25, limit=262144, until=None, more_input=False):
        """Exchange bytes on the separate raw Virtio port. No tty processing.

        Retry the unaccepted portion only. Drain console() if console_full.
        Set more_input for an early return after the last input byte.
        A marker stops the read right after its first occurrence in this slice.
        """
        raw = data.encode() if isinstance(data, str) else memoryview(data).cast("B")
        if (len(raw) > 262144 or type(wait_ms) is not int or not 1 <= wait_ms <= 120000
                or type(limit) is not int or not 1 <= limit <= 262144 or type(more_input) is not bool):
            raise ValueError("use up to 262144 bytes per direction, 1–120000 ms and a boolean more_input")
        opts = {"more_input": True} if more_input else {}
        if until is not None:
            marker = until.encode() if isinstance(until, str) else memoryview(until).cast("B")
            if not 1 <= len(marker) <= 256:
                raise ValueError("use a 1–256 byte port marker")
            opts["until_base64"] = base64.b64encode(marker).decode("ascii")
        reply = self._bytes_call("port_io", bytes(raw), wait_ms=wait_ms, limit=limit, **opts)
        if not reply["ok"]:
            from bloodbox import ToolError
            raise ToolError("port_io", reply)
        return PortIO(reply["stdout"], reply["input_bytes"], reply["running"],
                      reply["connected"], reply["console_full"])

    def console(self, data=b"", *, wait_ms=25, limit=16384, until=None, more_input=False):
        """Advance for up to wait_ms, stopping early at a marker or a full buffer.

        Input is raw. Retry data[result.accepted:] when the device is full.
        For one slice, until can be 1–256 bytes or UTF-8 text. Use expect()
        to match across slices. Set more_input while sending a longer input
        to return when device space opens. Output may include control bytes.
        """
        raw = data.encode() if isinstance(data, str) else memoryview(data).cast("B")
        if (len(raw) > 4096 or type(wait_ms) is not int or not 1 <= wait_ms <= 120000
                or type(limit) is not int or not 1 <= limit <= 16384):
            raise ValueError("use up to 4096 input bytes, 1-120000 ms and a 1-16384 byte output limit")
        if type(more_input) is not bool:
            raise ValueError("use a boolean more_input flag")
        opts = {"more_input": True} if more_input else {}
        if until is not None:
            marker = until.encode() if isinstance(until, str) else memoryview(until).cast("B")
            if not 1 <= len(marker) <= 256:
                raise ValueError("use a 1–256 byte console marker")
            opts["until_base64"] = base64.b64encode(marker).decode("ascii")
        reply = self.checked("console", stdin=base64.b64encode(raw).decode("ascii"),
                             stdin_base64=True, base64=True, wait_ms=wait_ms, limit=limit, **opts)
        return Console(base64.b64decode(reply["stdout"], validate=True), reply["input_bytes"],
                       reply["running"])

    def port_expect(self, marker, *, data=b"", timeout_ms=10000, max_bytes=1 << 20, poll_ms=25):
        """Exchange a larger stream on a raw port until a marker is received.

        Timeouts and console backpressure can follow a partial write. Use
        port_io() directly when exact progress must survive interruptions.
        """
        marker = marker.encode() if isinstance(marker, str) else memoryview(marker).tobytes()
        if not marker:
            raise ValueError("use a nonempty serial marker")
        return self._collect_console(marker, data, timeout_ms, max_bytes, poll_ms, port=True)

    def expect(self, marker, *, data=b"", timeout_ms=10000, max_bytes=1 << 20, poll_ms=25):
        """Send bytes and collect through the chunk containing marker.

        Timeout pauses the VM. It does not terminate a guest process. Input and
        output use the guest's serial settings, including any terminal echo.
        """
        marker = marker.encode() if isinstance(marker, str) else memoryview(marker).tobytes()
        if not marker:
            raise ValueError("use a nonempty serial marker")
        return self._collect_console(marker, data, timeout_ms, max_bytes, poll_ms)

    def wait_halt(self, data=b"", *, timeout_ms=60000, max_bytes=1 << 20, poll_ms=100):
        """Advance the serial guest until it requests reset, poweroff or otherwise halts.

        Send only the supplied bytes. A wait deadline or output limit can
        occur after input was consumed. Continue waiting without resending.
        """
        return self._collect_console(None, data, timeout_ms, max_bytes, poll_ms)

    def power_cycle(self, *, force=False):
        """Start a fresh kernel on these private disks, discarding guest RAM.

        Normally requires a halted guest. force=True is equivalent to cutting
        power to a running machine and may lose data still in guest caches.
        """
        if type(force) is not bool:
            raise TypeError("force must be a boolean")
        return self.checked("power_cycle", force=force)

    def _collect_console(self, marker, data, timeout_ms, max_bytes, poll_ms, *, port=False):
        pending = memoryview(data.encode() if isinstance(data, str) else data).cast("B")
        total = len(pending)
        minimum = len(marker) if marker is not None else 1
        if (type(timeout_ms) is not int or not 1 <= timeout_ms <= 3600000
                or type(max_bytes) is not int or not minimum <= max_bytes <= 64 << 20
                or type(poll_ms) is not int or not 1 <= poll_ms <= 120000):
            raise ValueError("use bounded output and a positive timeout")
        with self._lock:
            deadline = time.monotonic() + timeout_ms / 1000
            send, receive = (262144, 262144) if port else (4096, 16384)
            operation = self.port_io if port else self.console
            output = bytearray()
            found = False
            trigger = marker[-256:] if marker else None
            until = trigger
            while True:
                left = math.ceil((deadline - time.monotonic()) * 1000)
                if left <= 0:
                    raise TimeoutError(f"serial deadline exceeded, last output {bytes(output[-512:])!r}")
                if len(output) == max_bytes:
                    raise BufferError(f"serial output exceeded {max_bytes} bytes")
                chunk = operation(pending[:send], wait_ms=min(left, poll_ms), until=until,
                                  more_input=len(pending) > send, limit=min(receive, max_bytes - len(output)))
                pending = pending[chunk.accepted:]
                previous = len(output)
                output.extend(chunk.data)
                if marker is None:
                    if not chunk.running:
                        reason = self.info().get("halt_reason", "unknown")
                        return Halt(reason, bytes(output), total - len(pending))
                    continue
                start = max(0, previous - len(marker) + 1)
                found = found or output.find(marker, start) != -1
                if found and not pending:
                    return bytes(output)
                if port and chunk.console_full:
                    raise BufferError(f"drain the console after {total - len(pending)} accepted port bytes")
                if not chunk.running:
                    raise EOFError(f"serial guest halted, last output {bytes(output[-512:])!r}")
                if chunk.data:
                    # The next slice can complete a marker begun in this one.
                    # Any later complete match also ends with this suffix.
                    n = min(len(output), len(trigger) - 1)
                    while n and not output.endswith(trigger[:n]):
                        n -= 1
                    until = trigger[n:]

    def shell(self, command, *, timeout_ms=10000, max_bytes=1 << 20):
        """Run one command in a fresh /bin/sh on a ready, trusted fixture console.

        The serial line merges stdout, stderr and any concurrent console output.
        For login prompts or arbitrary binary protocols use console() or expect().
        """
        if not isinstance(command, str) or "\0" in command:
            raise ValueError("use a shell command without NUL bytes")
        token = secrets.token_hex(12)
        # Only the evaluated printf emits the marker, never the terminal echo.
        script = (f"printf '\\036{token}\\037'; /bin/sh -c {shlex.quote(command)}; "
                  f"printf '\\036%d\\037{token}\\036' \"$?\"\n").encode()
        if len(script) > 4096:
            raise ValueError("command exceeds a canonical TTY line")
        begin = f"\x1e{token}\x1f".encode()
        end = f"\x1f{token}\x1e".encode()
        reply = self.expect(end, data=script, timeout_ms=timeout_ms, max_bytes=max_bytes)
        left = reply.find(begin)
        right = reply.find(end, left + len(begin))
        body, sep, status = reply[left + len(begin):right].rpartition(b"\x1e")
        if left < 0 or right < 0 or not sep or not status.isdigit() or len(status) > 3 or int(status) > 255:
            raise RuntimeError("malformed serial shell reply")
        return {"ok": status == b"0", "code": int(status),
                "stdout": body.replace(b"\r\n", b"\n").decode("utf-8", "replace"), "stderr": ""}
