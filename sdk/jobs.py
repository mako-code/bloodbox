"""Services and loopback requests executed wholly inside one Linux guest."""
import base64
from dataclasses import dataclass
from http.client import HTTPResponse, IncompleteRead
from io import BytesIO
import json
import re

from sdk.streams import closing_handle


class Job:
    """A numbered slot. After a restore the slot follows the restored process."""

    def __init__(self, vm, slot):
        if type(slot) is not int or not 1 <= slot <= 8:
            raise ValueError("use a service slot 1-8")
        self.vm = vm
        self.slot = slot
        self.closed = False

    def poll(self, *, wait_ms=0, limit=16384, base64=False):
        """Return exit status or running=True and the latest bytes of each log."""
        if self.closed:
            raise ValueError("closed job handle")
        return self.vm.call("job_poll", slot=self.slot, wait_ms=wait_ms, limit=limit, base64=base64)

    def wait(self, timeout_ms=10000, **options):
        """Wait for exit up to timeout_ms of guest execution. Return a result even on failure."""
        r = self.poll(wait_ms=timeout_ms, **options)
        if r.get("running"):
            raise TimeoutError(f"job {self.slot} still running")
        return r

    def pause(self, *, timeout_ms=5000):
        """Wait for the guest kernel to freeze this service and its descendants."""
        if self.closed:
            raise ValueError("closed job handle")
        return self.vm.checked("job_pause", slot=self.slot, timeout_ms=timeout_ms)

    def resume(self):
        """Let the service run on subsequent guest calls."""
        if self.closed:
            raise ValueError("closed job handle")
        return self.vm.checked("job_resume", slot=self.slot)

    def stop(self, *, limit=16384, base64=False):
        """Stop the entire tree and release its slot, retaining the final logs in the reply."""
        if self.closed:
            return
        r = self.vm.call("job_stop", slot=self.slot, limit=limit, base64=base64)
        if r.get("running") is False:
            self.closed = True
        return r

    def __enter__(self):
        return self

    def __exit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            self.stop()


@dataclass(frozen=True)
class Response:
    status: int
    reason: str
    headers: tuple[tuple[str, str], ...]
    body: bytes

    @property
    def text(self):
        """The body, decoded as UTF-8."""
        return self.body.decode("utf-8")

    def json(self):
        """Decode the body as JSON."""
        return json.loads(self.body)


class _Wire:
    """Let the HTTP response parser consume bounded bytes without opening a socket."""
    def __init__(self, message):
        self.message = message

    def makefile(self, mode):
        return BytesIO(self.message)


def request(vm, port, path="/", *, method="GET", headers=None, body=b"", timeout_ms=5000,
            max_bytes=262144):
    """One loopback HTTP/1.1 exchange. No redirects, host connections or implicit credentials."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid guest port")
    if type(max_bytes) is not int or not 1 <= max_bytes <= 262144:
        raise ValueError("invalid response budget")
    if not re.fullmatch(r"/[!-~]*", path) or not re.fullmatch("[A-Z]{1,16}", method):
        raise ValueError("use an uppercase HTTP method and an encoded absolute path")
    data = body.encode() if isinstance(body, str) else body
    if not isinstance(data, bytes):
        raise TypeError("use a bytes or str request body")
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", "Connection: close",
             f"Content-Length: {len(data)}"]
    reserved = {"connection", "content-length", "transfer-encoding", "host", "expect"}
    for key, value in (headers or {}).items():
        if (key.lower() in reserved or not re.fullmatch("[a-zA-Z0-9_-]+", key)
                or not re.fullmatch("[ -~]*", value)):
            raise ValueError("invalid or reserved request header")
        lines.append(f"{key}: {value}")
    wire = ("\r\n".join(lines)+"\r\n\r\n").encode("ascii") + data
    if len(wire) > 262144:
        raise ValueError("HTTP request exceeds 256 KiB")
    r = vm.tcp_bytes(port, wire, timeout_ms=timeout_ms, limit=max_bytes)
    if r["timed_out"]:
        raise TimeoutError("guest HTTP request timed out")
    if not r["ok"]:
        raise OSError(r["stderr"].decode("utf-8", "replace"))
    if r["stdout_truncated"]:
        raise OverflowError("HTTP response exceeded the wire budget")
    raw = r["stdout"]
    with HTTPResponse(_Wire(raw), method=method) as response:
        response.begin()
        expected = response.length
        content = response.read(max_bytes + 1)
        if expected is not None and len(content) != expected:
            raise IncompleteRead(content, expected - len(content))
        return Response(response.status, response.reason, tuple(response.getheaders()), content)


def tool_steps(steps):
    """Only listed fields can reach the guest. Keep the caller's dictionaries intact."""
    allowed = {"read": {"path", "offset"}, "write": {"path", "data"},
               "python": {"source", "forked"}, "shell": {"source", "forked"},
               "javascript": {"source"}, "cell_close": set()}
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= 128:
        raise ValueError("provide 1-128 steps")
    group = []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("op"), str):
            raise ValueError("each step requires an op")
        item = step.copy()
        op = item.pop("op")
        if op == "exec":
            command_list([item], 1, 1)
        elif op not in allowed or set(item) - allowed[op]:
            raise ValueError("invalid step or unsupported step fields")
        elif op == "write" and not isinstance(item.get("data"), (str, bytes)):
            raise ValueError("write requires data")
        key = "data" if op == "write" else "stdin"
        if isinstance(item.get(key), bytes):
            item[key] = base64.b64encode(item[key]).decode("ascii")
            item["base64" if op == "write" else "stdin_base64"] = True
        group.append(dict(op=op, **item))
    return group


def command_list(commands, minimum, maximum):
    """Validate the entire list before running the first command."""
    if not isinstance(commands, (list, tuple)) or not minimum <= len(commands) <= maximum:
        raise ValueError(f"provide {minimum}-{maximum} commands")
    requests = []
    for item in commands:
        options = dict(item) if isinstance(item, dict) else {
            "cmd" if isinstance(item, str) else "argv": item}
        if (set(options) - {"argv", "cmd", "cwd", "env", "stdin"}
                or ("argv" in options) == ("cmd" in options)):
            raise ValueError("specify cmd or argv and optionally cwd, env and stdin")
        if "argv" in options:
            command = options.pop("argv")
            if not (isinstance(command, (list, tuple)) and command and
                    all(isinstance(s, str) for s in command)):
                raise ValueError("provide a nonempty argument list")
        else:
            command = options.pop("cmd")
            if not isinstance(command, str) or not command:
                raise ValueError("provide a nonempty shell script")
        requests.append((command, options))
    return requests


def parallel(vm, commands, *, concurrency=4, timeout_ms=10000, limit=16384, base64=False, first_slot=1):
    """Run waves of guest jobs on the same filesystem and return results in order.

    Each wave has one elapsed-time budget, including job startup. A command can
    be a shell string, argv, or a dict of cmd/argv, cwd, env and stdin. Only
    slots allocated by this call are released. Other guest jobs keep running.
    """
    from contextlib import ExitStack
    import math
    import time
    if (type(concurrency) is not int or type(first_slot) is not int or
            not 1 <= concurrency <= 8 or not 1 <= first_slot <= 9 - concurrency):
        raise ValueError("the job range must fit in slots 1-8")
    if (type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000 or
            type(limit) is not int or not 1 <= limit <= 65536 or type(base64) is not bool):
        raise ValueError("use 1-120000 ms, 1-65536 log bytes and a boolean base64 flag")
    requests = command_list(commands, 0, 256)
    results = []
    with vm._lock:
        for index in range(0, len(requests), concurrency):
            with ExitStack() as stack:
                jobs = []
                end = time.monotonic() + timeout_ms / 1000
                for pos, (command, options) in enumerate(requests[index:index + concurrency]):
                    job = vm.start_job(command, slot=first_slot + pos, **options)
                    stack.callback(job.stop)
                    jobs.append(job)
                for job in jobs:
                    left = max(0, min(timeout_ms, math.ceil((end - time.monotonic()) * 1000)))
                    result = job.poll(wait_ms=left, limit=limit, base64=base64)
                    if result.get("running"):
                        result = job.stop(limit=limit, base64=base64)
                        result.update(ok=False, timed_out=True, code=124)
                    elif result.get("running") is None:
                        from bloodbox import ToolError
                        raise ToolError("job_poll", result)
                    else:
                        job.stop(limit=1)
                    if not job.closed:
                        raise RuntimeError(f"could not release guest job {job.slot}")
                    results.append(result)
    return results
