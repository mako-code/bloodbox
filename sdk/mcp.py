"""An MCP server whose model can copy its VM, up to a limit set by the operator.

Every VM is an ordinary controller process. This module routes calls, answers
protocol messages and counts VMs. Tool arguments are checked by the same code
as in a session without forks, inside the controller which runs them.
"""
import collections
import json
import os
import select
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bloodbox import Box  # noqa: E402

LIMIT = 1 << 20
MAX_FORKS = 64
VM = {"type": "integer", "minimum": 0,
      "description": "VM number from fork. Omit for the main VM, number 0."}


def _tools(limit):
    number = {"type": "integer", "minimum": 1}
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    one = {"type": "object", "properties": {"vm": number}, "required": ["vm"],
           "additionalProperties": False}
    return [
        {"name": "fork",
         "description": "Copy a running VM with its files, memory and processes. Returns the numbers "
                        "of the new VMs. Pass vm to any other tool to work in a copy. Copies are "
                        f"independent and calls to different VMs run at the same time. At most {limit} "
                        "copies at once. Finish marks and savepoints first.",
         "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
             "vm": VM, "count": {"type": "integer", "minimum": 1, "maximum": limit}}}},
        {"name": "forks", "description": "List the VMs in use.", "inputSchema": empty},
        {"name": "adopt_fork",
         "description": "Continue with this copy as the main VM and discard the previous main VM.",
         "inputSchema": one},
        {"name": "close_fork", "description": "Discard a copy and everything in it.", "inputSchema": one},
    ]


class _Invalid(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


class _Vm:
    """One controller and the thread which owns its calls, in order."""

    def __init__(self, server, box):
        self.server, self.box = server, box
        self.queue = collections.deque()
        self.ready = threading.Condition()
        self.writing = threading.Lock()
        self.current = None
        self.cancelled = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def add(self, id, work):
        with self.ready:
            self.queue.append((id, work))
            self.ready.notify()

    def finish(self):
        """Close the VM after the calls accepted so far."""
        self.add(None, None)

    def cancel(self, id):
        with self.ready:
            for item in self.queue:
                if item[1] is not None and item[0] == id:
                    self.queue.remove(item)
                    return True
            if self.current is None or self.current[0] != id:
                return False
            self.cancelled = True
        line = json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                           "params": {"requestId": id}}, separators=(",", ":"))
        try:
            with self.writing:
                self.box.process.stdin.write(line.encode() + b"\n")
                self.box.process.stdin.flush()
        except (OSError, ValueError):
            pass  # the controller has gone, its owner reports that
        return True

    def model(self, op, source):
        """One request of the controller protocol, open to a cancellation meanwhile."""
        line = Box._line(op, {"source": source})
        if len(line) > LIMIT:
            raise _Invalid(-32600, "Frame exceeds 1 MiB")
        with self.box._lock:
            with self.writing:
                self.box.process.stdin.write(line)
                self.box.process.stdin.flush()
            reply = self.box._read_reply(op)
        if not reply["ok"]:
            raise RuntimeError(reply["error"])
        return reply["stdout"]

    def _run(self):
        while True:
            with self.ready:
                self.current = None
                while not self.queue:
                    self.ready.wait()
                self.current = self.queue.popleft()
                self.cancelled = False
                id, work = self.current
            if work is None:
                break
            try:
                answer = work(self)
            except _Invalid as error:
                answer = _error(id, error.code, str(error))
            except Exception as error:
                answer = _text(id, {"code": 1, "error": str(error) or type(error).__name__}, True)
            if answer and not self.cancelled:
                self.server.send(answer)
            self.server.done()
        try:
            self.box.close()
        finally:
            self.server.closed(self)


def _error(id, code, message):
    return json.dumps({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})


def _result(id, value):
    return json.dumps({"jsonrpc": "2.0", "id": id, "result": value}, ensure_ascii=False)


def _text(id, value, failed=False):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return _result(id, {"content": [{"type": "text", "text": text}], "isError": failed})


class Server:
    def __init__(self, box, limit, tools=""):
        self.limit = limit
        self.lock = threading.Condition()
        self.output = threading.Lock()
        self.pending = 0
        self.next = 1
        self.gone = threading.Event()
        self.initialized = False
        main = _Vm(self, box)
        self.vms = {0: main}
        self.alive = {main}
        self.reserved = 0
        self.selection = tools
        catalog = json.loads(main.model("model_tools", tools))["tools"]
        for tool in catalog if limit else ():
            tool["inputSchema"]["properties"]["vm"] = VM
        self.names = {tool["name"] for tool in catalog}
        self.catalog = {"tools": (_tools(limit) if limit else []) + catalog}

    def send(self, line):
        try:
            with self.output:
                sys.stdout.buffer.write(line.encode() + b"\n")
                sys.stdout.buffer.flush()
        except (OSError, ValueError):
            self.gone.set()

    def done(self):
        with self.lock:
            self.pending -= 1
            self.lock.notify_all()

    def closed(self, vm):
        with self.lock:
            self.alive.discard(vm)
            self.lock.notify_all()

    def _submit(self, vm, id, work):
        with self.lock:
            self.pending += 1
        vm.add(id, work)

    def _find(self, args, required=False):
        number = args.pop("vm", None if required else 0)
        if type(number) is not int or number < 0 or (required and not number):
            raise _Invalid(-32602, "Invalid tool arguments")
        with self.lock:
            vm = self.vms.get(number)
        if vm is None:
            raise _Invalid(-32602, f"No VM {number}")
        return number, vm

    def handle(self, line):
        try:
            message = json.loads(line, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            return self.send(_error(None, -32700, "Invalid JSON"))
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or \
                not isinstance(message.get("method"), str):
            return self.send(_error(None, -32600, "Invalid JSON-RPC request"))
        method, params = message["method"], message.get("params", {})
        if "id" not in message:
            if method == "notifications/cancelled" and isinstance(params, dict):
                self._cancel(params.get("requestId"))
            return None
        id = message["id"]
        if type(id) not in (int, str):
            return self.send(_error(None, -32600, "Invalid request ID"))
        try:
            self._request(id, method, params)
        except _Invalid as error:
            self.send(_error(id, error.code, str(error)))

    def _cancel(self, id):
        with self.lock:
            vms = list(self.alive)
        for vm in vms:
            queued = len(vm.queue)
            if vm.cancel(id):
                if len(vm.queue) < queued:
                    self.done()
                return

    def _request(self, id, method, params):
        if method == "initialize":
            self.initialized = True
            return self.send(_result(id, {
                "protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                "serverInfo": {"name": "bloodbox", "version": "0.1.10"}}))
        if method == "ping":
            return self.send(_result(id, {}))
        if not self.initialized:
            raise _Invalid(-32002, "Initialize first")
        if method == "tools/list":
            return self.send(_result(id, self.catalog))
        if method != "tools/call":
            raise _Invalid(-32601, "Method not found")
        if not isinstance(params, dict):
            raise _Invalid(-32602, "Missing params")
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(args, dict):
            raise _Invalid(-32602, "Invalid tool arguments")
        args = dict(args)
        if not self.limit and name not in self.names:
            raise _Invalid(-32602, "Unknown tool")
        if name == "fork":
            count = args.pop("count", 1)
            _, vm = self._find(args)
            if args or type(count) is not int or not 1 <= count <= self.limit:
                raise _Invalid(-32602, "Invalid tool arguments")
            return self._submit(vm, id, lambda vm: self._fork(id, vm, count))
        if name == "forks":
            if args:
                raise _Invalid(-32602, "Invalid tool arguments")
            with self.lock:
                return self.send(_text(id, {"code": 0, "vms": sorted(self.vms), "limit": self.limit}))
        if name in ("close_fork", "adopt_fork"):
            number, vm = self._find(args, True)
            if args:
                raise _Invalid(-32602, "Invalid tool arguments")
            with self.lock:
                del self.vms[number]
                if name == "adopt_fork":
                    vm, self.vms[0] = self.vms[0], vm
            vm.finish()
            return self.send(_text(id, {"code": 0}))
        if name not in self.names:
            raise _Invalid(-32602, "Unknown tool")
        if not self.limit and "vm" in args:
            raise _Invalid(-32602, "Invalid tool arguments")
        _, vm = self._find(args)
        source = json.dumps({"jsonrpc": "2.0", "id": id, "method": "tools/call",
                             "params": {"name": name, "arguments": args}}, ensure_ascii=False)
        self._submit(vm, id, lambda vm: vm.model("model", source))

    def _fork(self, id, vm, count):
        with self.lock:
            # A discarded copy counts until its memory is free again.
            self.lock.wait_for(lambda: len(self.alive) - 1 + self.reserved + count <= self.limit
                               or len(self.vms) - 1 + self.reserved + count > self.limit, timeout=10)
            if len(self.alive) - 1 + self.reserved + count > self.limit:
                return _text(id, {"code": 1, "error": f"at most {self.limit} copies, close one first"}, True)
            self.reserved += count
        boxes = []
        try:
            with vm.box.template() as template:
                for _ in range(count):
                    boxes.append(template.branch())
            created = []
            for box in boxes:
                copy = _Vm(self, box)
                with self.lock:
                    self.alive.add(copy)
                created.append(copy)
            for copy in created:
                copy.model("model_tools", self.selection)
        except BaseException:
            for box in boxes:
                box.close()
            with self.lock:
                self.alive -= {copy for copy in self.alive if copy.box in boxes}
            raise
        finally:
            with self.lock:
                self.reserved -= count
        with self.lock:
            numbers = list(range(self.next, self.next + count))
            self.next += count
            self.vms.update(zip(numbers, created))
        return _text(id, {"code": 0, "vms": numbers})

    def _wait(self, timeout, stdin):
        """Return whether input is ready. Notice a client which stopped reading."""
        poll = select.poll()
        if stdin is not None:
            poll.register(stdin, select.POLLIN)
        poll.register(1, 0)
        events = dict(poll.poll(timeout))
        if events.get(1, 0) & (select.POLLERR | select.POLLHUP):
            self.gone.set()
        return stdin in events

    def serve(self, patch=None):
        data, skipping = b"", False
        while not self.gone.is_set():
            if not self._wait(250, 0):
                continue
            chunk = os.read(0, 65536)
            if not chunk:
                break
            data += chunk
            while (end := data.find(b"\n")) >= 0:
                line, data = data[:end], data[end + 1:]
                if skipping or len(line) > LIMIT:
                    skipping = False
                    self.send(_error(None, -32600, "Frame exceeds 1 MiB"))
                elif line.strip():
                    self.handle(line)
            if len(data) > LIMIT:
                data, skipping = b"", True
        # Finish accepted calls for a client which only closed its input.
        while not self.gone.is_set():
            with self.lock:
                if self.lock.wait_for(lambda: not self.pending, timeout=0.25):
                    break
            self._wait(0, None)
        with self.lock:
            vms = list(self.alive)
            main = self.vms[0]
        if self.gone.is_set():
            for vm in vms:
                if patch and vm is main:
                    self._abandon(vm)
                else:
                    vm.box.process.kill()
        if patch:
            _write_patch(main.box, patch)
        for vm in vms:
            vm.finish()
        for vm in vms:
            vm.thread.join(5)


    @staticmethod
    def _abandon(vm):
        with vm.ready:
            vm.queue.clear()
            current = vm.current
        if current is not None:
            vm.cancel(current[0])


def _write_patch(box, path):
    text = box.diff()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(text.encode())


def main():
    import argparse
    parser = argparse.ArgumentParser(prog="bloodbox mcp", description=__doc__.split("\n")[0])
    parser.add_argument("--forks", type=int, default=0)
    parser.add_argument("--patch", help="write the main VM's workspace changes here at the end")
    parser.add_argument("--allow", action="append")
    parser.add_argument("--limit-cpus", type=float)
    parser.add_argument("--limit-memory", type=int)
    parser.add_argument("--tools", default="")
    parser.add_argument("image")
    parser.add_argument("snapshot", nargs="?")
    args = parser.parse_args()
    if not 1 <= args.forks <= MAX_FORKS and not (args.forks == 0 and args.patch):
        parser.error(f"use --forks 1-{MAX_FORKS}")
    if args.patch and os.path.lexists(args.patch):
        parser.error(f"{args.patch} already exists")
    env = os.environ.get
    # The controller reads these itself in a session without forks.
    options = dict(memory=int(env("BLOODBOX_MEMORY_MIB", "0")) or None, cpus=int(env("BLOODBOX_CPUS", "1")),
                   workspace=env("BLOODBOX_WORKSPACE") or None, volume=env("BLOODBOX_VOLUME") or None,
                   kernel=env("BLOODBOX_KERNEL") or None,
                   mitigations=env("BLOODBOX_MITIGATIONS") or "auto", boot=env("BLOODBOX_BOOT") or "auto")
    limits = {k: v for k, v in (("cpus", args.limit_cpus), ("memory", args.limit_memory)) if v is not None}
    try:
        box = Box(args.image, snapshot=args.snapshot, transport="pipe", allow_hosts=args.allow,
                  limits=limits or None, **options)
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))
    try:
        server = Server(box, args.forks, args.tools)
    except RuntimeError as error:
        box.close()
        parser.error(str(error))
    # A client may follow a closed pipe with SIGTERM. The wait ends either way.
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: server.gone.set())
    try:
        server.serve(args.patch)
    except (ValueError, OSError, RuntimeError) as error:
        print(f"bloodbox mcp: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
