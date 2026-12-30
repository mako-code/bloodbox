"""One private shared request buffer per Linux VMM. No guest mapping."""
import ctypes as c
import fcntl
import json
import mmap
import struct
import os
from pathlib import Path

_lib = c.CDLL(str(Path(__file__).resolve().parents[1] / "build/libbbchannel.so"))
_lib.bb_rpc_size.argtypes = []
_lib.bb_rpc_size.restype = c.c_size_t
_lib.bb_rpc_init.argtypes = [c.c_void_p]
_lib.bb_rpc_init.restype = None
_lib.bb_rpc_call.argtypes = [c.c_void_p, c.c_int, c.c_int, c.c_char_p, c.c_size_t,
                             c.c_uint, c.POINTER(c.c_void_p)]
_lib.bb_rpc_call.restype = c.c_int
_lib.bb_rpc_frame.argtypes = [c.c_void_p, c.c_int, c.c_int, c.c_char_p, c.c_size_t,
                              c.c_char_p, c.c_size_t, c.c_uint, c.POINTER(c.c_void_p)]
_lib.bb_rpc_frame.restype = c.c_int

# Microsecond upper bounds for the brief interval in which the caller
# expects a reply without a scheduler round trip. Longer operations and
# large messages block immediately. Neither peer polls while idle.
_SPIN_US = {"ping": 110, "info": 50, "read": 220, "read_many": 250,
            "write": 325, "edit": 400, "jobs": 100, "readlink": 165,
            "original_link": 165, "original": 220}
# Interpreter startup and long cells should sleep immediately. Only opt
# into a short spin after seeing a fast reply for this interpreter.
_CELL_US = {"shell": 175, "python": 300, "javascript": 350}


# Only losslessly encodable, small text calls use this private frame.
# The same Blood tool validates budgets, paths, guest state and results.
# If a field does not fit, send it through the ordinary JSON encoder.
_TEXT = {
    "exec": (1, "cmd", {"cmd", "stdin", "capture", "limit", "timeout_ms", "base64"}),
    "read": (2, "path", {"path", "offset", "limit", "timeout_ms", "base64"}),
    "write": (3, "path", {"path", "data", "timeout_ms", "base64"}),
    "ping": (4, "", {"timeout_ms"}),
    "shell": (5, "source", {"source", "capture", "limit", "timeout_ms", "base64", "forked"}),
    "python": (6, "source", {"source", "capture", "limit", "timeout_ms", "base64", "forked"}),
    "javascript": (7, "source", {"source", "capture", "limit", "timeout_ms", "base64"}),
}
_CAPTURE = {"head": 0, "tail": 1, "head_tail": 2}
_REQUEST = struct.Struct("<BBHIIQI")
_RESPONSE = struct.Struct("<IIIII")

_GROUP_HEADER = struct.Struct("<BBBBII")
_GROUP_REPLY = struct.Struct("<IIQ")
_REWIND = struct.Struct("<Q")
_STEP = struct.Struct("<IIIQ")
_GROUP_OPTIONS = {"timeout_ms", "capture", "limit", "base64", "atomic", "dry_run", "stop_on_error"}
_GROUP_ARGS = {"run_steps": _GROUP_OPTIONS | {"steps"}, "exec_many": _GROUP_OPTIONS | {"commands"}}
_GROUP_ARGS["trial"] = (_GROUP_OPTIONS - {"atomic", "dry_run"}) | {"steps", "language", "to_mark"}
_ACTIONS = {
    "exec": (1, "cmd", {"op", "cmd", "stdin"}),
    "read": (2, "path", {"op", "path", "offset"}),
    "write": (3, "path", {"op", "path", "data"}),
    "cell_close": (4, "", {"op"}),
    "shell": (5, "source", {"op", "source", "forked"}),
    "python": (6, "source", {"op", "source", "forked"}),
    "javascript": (7, "source", {"op", "source"}),
}


def _encode_group(op, args):
    """Return None to use JSON for anything we can't express exactly."""
    commands = op == "exec_many"
    worker = op == "trial"
    if worker and (args.get("language") != "steps" or args.get("to_mark") is not True):
        return None
    steps = args.get("commands" if commands else "steps")
    atomic = args.get("atomic", True)
    dry = args.get("dry_run", worker)
    stop = args.get("stop_on_error", True)
    capture = args.get("capture", "head")
    timeout = args.get("timeout_ms", 10000)
    limit = args.get("limit", 16384)
    if (type(steps) not in (tuple, list) or not 1 <= len(steps) <= 128
            or not args.keys() <= _GROUP_ARGS[op] or args.get("base64", False) is not False
            or type(atomic) is not bool or type(dry) is not bool or type(stop) is not bool
            or type(capture) is not str or capture not in _CAPTURE
            or type(timeout) is not int or not 1 <= timeout <= 120000
            or type(limit) is not int or not 1 <= limit <= 262144):
        return None
    flags = atomic | dry << 1 | stop << 2 | commands << 3 | worker << 4
    chunks = [_GROUP_HEADER.pack(4, len(steps), _CAPTURE[capture], flags, timeout, limit)]
    length = _GROUP_HEADER.size
    for step in steps:
        if type(step) is not dict or (commands and "op" in step):
            return None
        action = "exec" if commands else step.get("op")
        if type(action) is not str or action not in _ACTIONS:
            return None
        kind, key, allowed = _ACTIONS[action]
        text = step.get(key, "")
        data = step.get("data") if kind == 3 else step.get("stdin", "")
        forked = step.get("forked", False)
        offset = step.get("offset", 0)
        if (not step.keys() <= allowed or type(text) is not str or type(data) is not str
                or type(forked) is not bool or type(offset) is not int or not 0 <= offset < 1 << 63
                or length + len(text) + len(data) > 131072):
            return None
        text, data = text.encode(), data.encode()
        length += _STEP.size + len(text) + len(data)
        if length > 131072:
            return None
        chunks.extend((_STEP.pack(kind + 3*forked, len(text), len(data), offset), text, data))
    return b"".join(chunks)


def _group_result(packet, frame):
    if not packet:
        raise RuntimeError("empty group reply")
    if packet[0] not in (4, 5):
        return json.loads(packet)
    if len(packet) < _GROUP_REPLY.size:
        raise RuntimeError("incomplete group reply")
    tag, limit, elapsed = _GROUP_REPLY.unpack_from(packet)
    _, count, _, flags, _, requested = _GROUP_HEADER.unpack_from(frame)
    worker = bool(flags & 16)
    if (tag != (5 if worker else 4) or bool(flags & 2) != worker or
            limit != min(requested, 262144//count-40)):
        raise RuntimeError("invalid group reply")
    pos = _GROUP_REPLY.size
    extra = {}
    if worker:
        if len(packet) < pos + _REWIND.size:
            raise RuntimeError("missing worker rewind")
        extra["rewind_us"], = _REWIND.unpack_from(packet, pos)
        pos += _REWIND.size
    results = []
    for _ in range(count):
        if pos + _STEP.size > len(packet):
            raise RuntimeError("incomplete step")
        running, out, err, us = _STEP.unpack_from(packet, pos)
        pos += _STEP.size
        if running > 2 or out > limit or err > limit or pos + out + err > len(packet):
            raise RuntimeError("invalid step result")
        row = dict(ok=True, code=0, stdout=packet[pos:pos+out].decode(),
                   stderr=packet[pos+out:pos+out+err].decode(), timed_out=False,
                   stdout_bytes=out, stderr_bytes=err, stdout_truncated=False,
                   stderr_truncated=False, elapsed_us=us)
        if running:
            row["running"] = running == 2
        results.append(row)
        pos += out + err
    if pos != len(packet):
        raise RuntimeError("unexpected data after steps")
    return dict(ok=True, code=0, stdout="", stderr="", stdout_bytes=0, stderr_bytes=0,
                stdout_truncated=False, stderr_truncated=False, timed_out=False, results=results,
                stream_limit=limit, rolled_back=worker, reflink=False, elapsed_us=elapsed, **extra)


class Channel:
    compact_enabled = True
    binary_enabled = True

    def __init__(self, fd):
        size = _lib.bb_rpc_size()
        os.ftruncate(fd, size)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        self._file = mmap.mmap(fd, size)
        self._ptr = c.addressof(c.c_ubyte.from_buffer(self._file))
        _lib.bb_rpc_init(self._ptr)
        self._response = c.c_void_p()
        self._fast_cell = None

    def text(self, proc, op, args):
        if op == "run_steps" or op == "exec_many" or (op == "trial" and args.get("language") == "steps"):
            frame = _encode_group(op, args)
            if frame is None:
                return None
            result = _group_result(self._packet(proc, frame, len(frame), 0), frame)
            self._observe(op, result)
            return result
        fields = _TEXT.get(op)
        if not fields or args.get("base64", False) is not False:
            return None
        kind, key, allowed = fields
        if not args.keys() <= allowed:
            return None
        forked = args.get("forked", False)
        if type(forked) is not bool:
            return None
        if forked:
            kind += 3
        value = args.get(key, "")
        data = args.get("data" if kind == 3 else "stdin", "")
        timeout = args.get("timeout_ms", 10000)
        limit = args.get("limit", 16384)
        offset = args.get("offset", 0)
        capture = args.get("capture", "head")
        if (type(value) is not str or type(data) is not str or type(capture) is not str
                or len(value) + len(data) > 16360 or capture not in _CAPTURE
                or type(timeout) is not int or not 1 <= timeout <= 120000
                or type(limit) is not int or not 1 <= limit <= 262144
                or type(offset) is not int or not 0 <= offset < 1 << 63):
            return None
        value = value.encode()
        line = _REQUEST.pack(3, kind, _CAPTURE[capture], timeout, limit, offset, len(value)) + value + data.encode()
        if len(line) > 16384:
            return None
        wait = _SPIN_US.get(op, 0) if len(line) <= 8192 else 0
        if not forked and self._fast_cell == op and len(line) <= 1024:
            wait = _CELL_US[op]
        packet = self._packet(proc, line, len(line), wait)
        if packet[0] == 3 and len(packet) >= _RESPONSE.size:
            flags, code, out, err, elapsed = _RESPONSE.unpack_from(packet)
            pos = _RESPONSE.size
            if (flags not in (3, 259) or code > 255 or out > limit or err > limit
                    or pos + out + err != len(packet)):
                raise RuntimeError("invalid compact response")
            result = dict(ok=code == 0, code=code, stdout=packet[pos:pos+out].decode(),
                          stderr=packet[pos+out:].decode(), timed_out=False, stdout_bytes=out,
                          stderr_bytes=err, stdout_truncated=False, stderr_truncated=False,
                          reflink=False, elapsed_us=elapsed)
            if kind >= 5:
                result["running"] = flags == 259
        else:
            result = json.loads(packet)
        self._observe(op, result)
        return result

    def call(self, proc, op, line):
        if len(line) > (1 << 20) + 1:
            return dict(ok=False, code=1, error="request exceeds 1 MiB", stdout="", stderr="")
        # Drop the JSON Lines delimiter. Framing here is by byte count.
        wait = _SPIN_US.get(op, 0) if len(line) <= 8192 else 0
        if self._fast_cell == op and len(line) <= 1024:
            wait = _CELL_US[op]
        result = self._send(proc, line, len(line) - 1, wait)
        self._observe(op, result)
        return result

    def _send(self, proc, line, length, wait):
        return json.loads(self._packet(proc, line, length, wait))

    def _packet(self, proc, line, length, wait):
        if self._file.closed:
            raise RuntimeError("bloodbox closed")
        n = _lib.bb_rpc_call(self._ptr, proc.stdin.fileno(), proc.stdout.fileno(), line,
                             length, wait, self._response)
        if n <= 0:
            raise RuntimeError(f"bloodbox channel closed (status {proc.poll()})")
        return c.string_at(self._response.value, n)

    def binary(self, proc, op, header, data):
        """One metadata header plus a binary payload in either direction.

        Copy both streams before releasing the owning VM lock. No returned
        object may retain a view into the shared area.
        """
        if self._file.closed:
            raise RuntimeError("bloodbox closed")
        if len(header) + len(data) + 5 > 1 << 20:
            return dict(ok=False, code=1, error="request exceeds 1 MiB", stdout=b"", stderr=b"")
        wait = _SPIN_US.get(op, 0) if len(header) + len(data) <= 8192 else 0
        n = _lib.bb_rpc_frame(self._ptr, proc.stdin.fileno(), proc.stdout.fileno(), header, len(header),
                              data, len(data), wait, self._response)
        if n < 4:
            raise RuntimeError(f"bloodbox channel closed (status {proc.poll()})")
        start = self._response.value
        size = c.c_uint32.from_address(start).value
        if not 0 < size <= n - 4:
            raise RuntimeError("invalid binary response header")
        result = json.loads(c.string_at(start+4, size))
        out, err = result["stdout_bytes"], result["stderr_bytes"]
        if (type(out) is not int or type(err) is not int or not 0 <= out <= 262144 or
                not 0 <= err <= 262144 or size + out + err + 4 != n):
            raise RuntimeError("invalid binary response length")
        result["stdout"] = c.string_at(start+4+size, out)
        result["stderr"] = c.string_at(start+4+size+out, err)
        return result

    def _observe(self, op, result):
        if op in _CELL_US:
            self._fast_cell = op if (result.get("running") and
                                     result.get("elapsed_us", 1000000) < _CELL_US[op]) else None
        elif op in ("cell_close", "rewind", "stop", "restore", "trial", "run_steps"):
            self._fast_cell = None

    def batch(self, proc, requests):
        if len(requests) == 1:
            return [self.call(proc, *requests[0])]
        request = b"\0" + b"".join(line for _, line in requests)
        if len(request) > (1 << 20) or not 1 <= len(requests) <= 128:
            raise ValueError("invalid shared batch size")
        wait = 100 if len(requests) <= 4 and len(request) <= 1024 and all(
            op in _SPIN_US for op, _ in requests) else 0
        replies = []
        while len(replies) < len(requests):
            part = self._send(proc, request, len(request), wait)
            if not isinstance(part, list) or not 1 <= len(part) <= len(requests) - len(replies):
                raise RuntimeError("invalid shared batch response")
            replies.extend(part)
            request, wait = b"\1", 0
        for (op, _), reply in zip(requests, replies):
            self._observe(op, reply)
        return replies

    def close(self):
        self._file.close()
