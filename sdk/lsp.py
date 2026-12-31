"""A bounded LSP client for a language server on guest process pipes.

Exactly one outstanding request. Finish a whole message before releasing the
VM lock and never consume the next header. Attach by process ID after a
rewind or fork. Documents and server caches then come from the restored VM.
"""
import json
import re
import secrets
from urllib.parse import quote

from sdk.streams import FRAME, closing_handle, deadline, remaining

HEADER = 8192
MAX_BYTES = 8 << 20
MAX_MESSAGES = 2048
DEFAULT_TIMEOUT = 30000
NO_RESPONSE = object()


class LanguageServerError(RuntimeError):
    """The guest server returned a well-framed JSON-RPC error. It remains usable."""
    def __init__(self, method, error):
        self.method = method
        self.code = error["code"]
        self.data = error.get("data")
        super().__init__(f"{method} failed ({self.code}): {error['message']}")


class ProtocolError(ValueError):
    """A message could not be decoded safely, or did not match the outstanding request."""


def _path(path):
    if (not isinstance(path, str) or "\0" in path or len(path.encode()) > 4095 or
            any(part in ("", ".", "..") for part in path.split("/"))):
        raise ValueError("use a relative guest path without empty, '.' or '..' components")
    return path


def uri(path):
    """Return a file URI for a VM workspace path. Does not read the host."""
    return "file:///workspace" + ("/" + quote(_path(path)) if path != "" else "")


def _encode(message, budget):
    data = json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(data) > budget:
        raise OverflowError("language server message exceeds max_bytes")
    return b"Content-Length: %d\r\n\r\n" % len(data) + data


def _length(header):
    size = None
    for line in header[:-4].split(b"\r\n"):
        key, sep, value = line.partition(b":")
        if not sep or not re.fullmatch(rb"[A-Za-z0-9-]+", key) or any(c < 32 or c > 126 for c in value):
            raise ProtocolError("invalid language server header")
        if key.lower() == b"content-length":
            value = value.strip()
            if size is not None or not value.isdigit() or not 1 <= len(value) <= 9:
                raise ProtocolError("expected one unsigned Content-Length")
            size = int(value)
        elif key.lower() == b"content-type":
            for opt in value.lower().split(b";")[1:]:
                name, _, encoding = opt.strip().partition(b"=")
                if name.strip() == b"charset" and encoding.strip(b' "') not in (b"utf-8", b"utf8"):
                    raise ProtocolError("only UTF-8 messages are supported")
    if not size:
        raise ProtocolError("missing or empty Content-Length")
    return size


def _invalid_constant(value):
    raise ProtocolError("nonfinite JSON value")


def _decode(data):
    try:
        msg = json.loads(data.decode("utf-8"), parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as err:
        raise ProtocolError("invalid UTF-8 JSON message") from err
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        raise ProtocolError("expected JSON-RPC 2.0")
    if "id" in msg and type(msg["id"]) not in (int, str):
        raise ProtocolError("invalid JSON-RPC id")
    if "method" in msg:
        if not isinstance(msg["method"], str) or "result" in msg or "error" in msg:
            raise ProtocolError("invalid server request")
    elif "id" not in msg or ("result" in msg) == ("error" in msg):
        raise ProtocolError("invalid server response")
    if "error" in msg:
        error = msg["error"]
        if (not isinstance(error, dict) or type(error.get("code")) is not int or
                not isinstance(error.get("message"), str)):
            raise ProtocolError("invalid server error")
    return msg


def _position(line, character):
    if any(type(x) is not int or not 0 <= x < (1 << 31) for x in (line, character)):
        raise ValueError("use zero-based line and UTF-16 character offsets")
    return dict(line=line, character=character)


class LanguageServer:
    """Language Server Protocol over stdin and stdout of a guest process.

    Paths are relative to /workspace. The optional cwd selects the project
    root. The latest operation's notifications and stderr are available as
    events and stderr. They are delivered history, not a pending input queue.
    """
    def __init__(self, process, cwd="", *, max_bytes=MAX_BYTES):
        self.process = process
        self.vm = process.vm
        self.id = process.id
        self.cwd = _path(cwd) if cwd != "" else ""
        self.root_uri = uri(self.cwd)
        if type(max_bytes) is not int or not 1024 <= max_bytes <= 64 << 20:
            raise ValueError("use a 1 KiB to 64 MiB message budget")
        self.max_bytes = max_bytes
        self.events = []
        self.stderr = b""
        self.initialize_result = None

    @classmethod
    def start(cls, vm, command, *, cwd="", env=None, slot=0, initialization_options=None,
              capabilities=None, timeout_ms=DEFAULT_TIMEOUT, max_bytes=MAX_BYTES):
        """Start and initialize a server. Box.lsp() calls this."""
        deadline(timeout_ms)
        if capabilities is not None and not isinstance(capabilities, dict):
            raise TypeError("use a capabilities object")
        if cwd != "":
            _path(cwd)
        with vm._lock:
            process = vm.popen(command, cwd=cwd, env=env, slot=slot)
            try:
                server = cls(process, cwd, max_bytes=max_bytes)
                params = dict(processId=None, rootUri=server.root_uri, clientInfo={"name": "bloodbox"},
                              workspaceFolders=server._folders(),
                              capabilities=capabilities if capabilities is not None else {
                                  "general": {"positionEncodings": ["utf-16"]},
                                  "workspace": {"workspaceFolders": True, "configuration": True},
                                  "textDocument": {"diagnostic": {}, "hover": {"contentFormat": ["plaintext"]}},
                              })
                if initialization_options is not None:
                    params["initializationOptions"] = initialization_options
                init = server.request("initialize", params, timeout_ms=timeout_ms)
                if not isinstance(init, dict) or not isinstance(init.get("capabilities"), dict):
                    raise ProtocolError("expected server capabilities")
                server.initialize_result = init
                server.notify("initialized", {}, timeout_ms=timeout_ms)
                return server
            except BaseException as exc:
                with closing_handle(exc):
                    process.close()
                raise

    def _folders(self):
        return [dict(uri=self.root_uri, name=(self.cwd or "workspace").split("/")[-1])]

    def _answer(self, message):
        # No host paths, UI, arbitrary commands, editor or workspace
        # changes. The caller must explicitly approve and apply all edits.
        method = message["method"]
        reply = {"id": message["id"], "jsonrpc": "2.0"}
        if method == "workspace/configuration":
            params = message.get("params")
            items = params.get("items") if isinstance(params, dict) else None
            if not isinstance(items, list) or len(items) > 1024:
                raise ProtocolError("invalid configuration request")
            reply["result"] = [None] * len(items)
        elif method == "workspace/workspaceFolders":
            reply["result"] = self._folders()
        elif method == "workspace/applyEdit":
            reply["result"] = {"applied": False, "failureReason": "Explicit caller action required"}
        elif method in ("window/showMessageRequest", "window/workDoneProgress/create",
                        "workspace/diagnostic/refresh", "workspace/semanticTokens/refresh"):
            reply["result"] = None
        else:
            reply["error"] = {"code": -32601, "message": "Client method not supported"}
        return _encode(reply, self.max_bytes)

    def _exchange(self, outgoing, request_id, end, watch=None):
        # Read exactly one header line or the remainder of one body. Never
        # read past a response. stdin progress uses the very same pump so
        # server callbacks and a full stderr pipe cannot block large inputs.
        sent = consumed = messages = 0
        data = bytearray()
        length = 0
        result = NO_RESPONSE
        stalled = False
        while sent < len(outgoing) or data or length or ((request_id or watch) and result is NO_RESPONSE):
            ms = remaining(end)
            if not ms:
                if watch and not data and not length and sent == len(outgoing):
                    return result
                raise TimeoutError("language server timed out")
            chunk = bytes(memoryview(outgoing)[sent:sent+FRAME])
            if chunk:
                ms = min(ms, 10 if stalled else 0)
            limit = min(FRAME, length-len(data)) if length else HEADER-len(data)
            if limit <= 0:
                raise ProtocolError("language server header too long")
            part = self.process.io(chunk, readline=not length, limit=limit, wait_ms=ms)
            sent += part.accepted
            stalled = not (part.accepted or part.stdout or part.stderr)
            if part.paused:
                raise RuntimeError("language server is paused")
            consumed += len(part.stderr) + len(part.stdout)
            self.stderr = (self.stderr + part.stderr)[-65536:]
            if consumed > self.max_bytes:
                raise OverflowError("language server response exceeds max_bytes")
            if part.stdin_closed and sent < len(outgoing):
                raise BrokenPipeError("language server closed stdin")
            data += part.stdout
            if not length and data.endswith(b"\r\n\r\n"):
                length = _length(bytes(data))
                if length > self.max_bytes - consumed:
                    raise OverflowError("language server Content-Length exceeds remaining budget")
                data.clear()
            if length and len(data) == length:
                messages += 1
                if messages > MAX_MESSAGES:
                    raise ProtocolError("too many messages in one exchange")
                msg = _decode(data)
                data.clear()
                length = 0
                if "method" in msg:
                    self.events.append(msg)
                    if "id" in msg:
                        reply = self._answer(msg)
                        if len(outgoing) + len(reply) > self.max_bytes + HEADER:
                            raise OverflowError("server callbacks exceed max_bytes")
                        outgoing.extend(reply)
                    elif msg["method"] == watch and result is NO_RESPONSE:
                        result = msg
                elif request_id is None or msg["id"] != request_id or result is not NO_RESPONSE:
                    raise ProtocolError("unexpected language server response ID")
                else:
                    result = msg
            if part.stdout_eof and (length or data or ((request_id or watch) and result is NO_RESPONSE)):
                raise EOFError(f"language server closed stdout (exit {part.code})")
        return result

    def _send(self, method, params, timeout_ms, request):
        if not isinstance(method, str) or not method:
            raise ValueError("use a nonempty language server method")
        if params is not None and not isinstance(params, (dict, list)):
            raise TypeError("use an object or array for params")
        msg = dict(jsonrpc="2.0", method=method)
        if params is not None:
            msg["params"] = params
        if request:
            msg["id"] = secrets.token_hex(12)
        outgoing = bytearray(_encode(msg, self.max_bytes))
        with self.vm._lock:
            end = deadline(timeout_ms)
            self.events = []
            self.stderr = b""
            try:
                reply = self._exchange(outgoing, msg.get("id"), end)
            except BaseException as exc:
                # A partially delivered packet cannot be safely retried.
                # Retire this guest tree, leaving unrelated tools available.
                with closing_handle(exc):
                    self.close()
                raise
            if request:
                if "error" in reply:
                    raise LanguageServerError(method, reply["error"])
                return reply["result"]

    def request(self, method, params=None, *, timeout_ms=DEFAULT_TIMEOUT):
        """Send a request and return its result."""
        return self._send(method, params, timeout_ms, True)

    def notify(self, method, params=None, *, timeout_ms=DEFAULT_TIMEOUT):
        """Send a notification, which has no reply."""
        self._send(method, params, timeout_ms, False)

    def wait_for(self, method, *, timeout_ms=DEFAULT_TIMEOUT):
        """Wait for a new notification. Inspect events for those already delivered.

        A timeout at a clean message boundary leaves the process usable.
        """
        if not isinstance(method, str) or not method:
            raise ValueError("use a nonempty notification method")
        with self.vm._lock:
            end = deadline(timeout_ms)
            self.events = []
            self.stderr = b""
            try:
                result = self._exchange(bytearray(), None, end, watch=method)
            except BaseException as exc:
                with closing_handle(exc):
                    self.close()
                raise
            if result is NO_RESPONSE:
                raise TimeoutError("notification did not arrive")
            return result.get("params")

    def open_document(self, path, language_id, *, text=None, version=1, **options):
        """Open a document. Without text, its file is read from the workspace."""
        where = uri(_path(path))
        if not isinstance(language_id, str) or not language_id or type(version) is not int:
            raise ValueError("use a language ID and integer version")
        with self.vm._lock:
            if text is None:
                text = self.vm.get(path, max_bytes=self.max_bytes).decode("utf-8")
            if not isinstance(text, str):
                raise TypeError("use a text document")
            doc = dict(uri=where, languageId=language_id, version=version, text=text)
            self.notify("textDocument/didOpen", {"textDocument": doc}, **options)

    def change_document(self, path, text, *, version, **options):
        """Replace the open buffer. Explicitly write to the guest disk when desired."""
        if type(version) is not int or not isinstance(text, str):
            raise TypeError("use an integer version and text")
        self.notify("textDocument/didChange", {
            "textDocument": dict(uri=uri(_path(path)), version=version),
            "contentChanges": [{"text": text}]}, **options)

    def close_document(self, path, **options):
        """Close an open document."""
        self.notify("textDocument/didClose", {"textDocument": {"uri": uri(_path(path))}}, **options)

    def _at(self, method, path, line, character, *, context=None, **options):
        params = dict(textDocument=dict(uri=uri(_path(path))), position=_position(line, character))
        if context is not None:
            params["context"] = context
        return self.request("textDocument/" + method, params, **options)

    def hover(self, path, line, character, **options):
        """Describe the symbol at a position."""
        return self._at("hover", path, line, character, **options)

    def definition(self, path, line, character, **options):
        """Find where the symbol at a position is defined."""
        return self._at("definition", path, line, character, **options)

    def references(self, path, line, character, *, include_declaration=True, **options):
        """Find the uses of the symbol at a position."""
        return self._at("references", path, line, character,
                        context=dict(includeDeclaration=include_declaration), **options)

    def completion(self, path, line, character, **options):
        """List completions at a position."""
        return self._at("completion", path, line, character, **options)

    def symbols(self, path, **options):
        """List the symbols of a document."""
        return self.request("textDocument/documentSymbol", {"textDocument": {"uri": uri(_path(path))}}, **options)

    def diagnostics(self, path, **options):
        """Return errors and warnings of a document."""
        return self.request("textDocument/diagnostic", {"textDocument": {"uri": uri(_path(path))}}, **options)

    def shutdown(self, *, timeout_ms=DEFAULT_TIMEOUT):
        """Request a clean server exit and release its process slot."""
        with self.vm._lock:
            with self:
                self.request("shutdown", timeout_ms=timeout_ms)
                self.notify("exit", timeout_ms=timeout_ms)
                return self.process.communicate(timeout_ms=timeout_ms, max_bytes=self.max_bytes)

    def close(self):
        """End the server and its process tree."""
        self.process.close()

    def __enter__(self):
        return self

    def __exit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            self.close()


class AsyncLanguageServer:
    """LSP operations serialized by the owning AsyncBox, including cancellation."""
    def __init__(self, owner, server):
        self.vm = owner
        self._server = server
        self.id = server.id
        self.root_uri = server.root_uri
        self.initialize_result = server.initialize_result

    @property
    def events(self):
        return self._server.events

    @property
    def stderr(self):
        return self._server.stderr

    def _run(self, method, *args, **kwargs):
        return self.vm._run("_language_call", self._server, method, *args, **kwargs)

    async def request(self, method, params=None, **options):
        return await self._run("request", method, params, **options)

    async def notify(self, method, params=None, **options):
        return await self._run("notify", method, params, **options)

    async def wait_for(self, method, **options):
        return await self._run("wait_for", method, **options)

    async def open_document(self, path, language_id, **options):
        return await self._run("open_document", path, language_id, **options)

    async def change_document(self, path, text, **options):
        return await self._run("change_document", path, text, **options)

    async def close_document(self, path, **options):
        return await self._run("close_document", path, **options)

    async def hover(self, path, line, character, **options):
        return await self._run("hover", path, line, character, **options)

    async def definition(self, path, line, character, **options):
        return await self._run("definition", path, line, character, **options)

    async def references(self, path, line, character, **options):
        return await self._run("references", path, line, character, **options)

    async def completion(self, path, line, character, **options):
        return await self._run("completion", path, line, character, **options)

    async def symbols(self, path, **options):
        return await self._run("symbols", path, **options)

    async def diagnostics(self, path, **options):
        return await self._run("diagnostics", path, **options)

    async def shutdown(self, **options):
        return await self._run("shutdown", **options)

    async def close(self):
        if not self.vm.closed:
            await self._run("close")

    async def __aenter__(self):
        return self

    async def __aexit__(self, _typ, exc, _tb):
        with closing_handle(exc):
            await self.close()
