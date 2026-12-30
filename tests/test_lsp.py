"""Checked guest-only LSP sessions with exact byte boundaries and live forks."""
import unittest
import uuid

from bloodbox import Box, AsyncBox, LanguageServerError, ProtocolError, ROOT, workspace_uri
from bench.project import GO, TYPESCRIPT

SMP = (ROOT / "build/vmlinux-smp").is_file()
PYTHON = unittest.skipUnless((ROOT / "build/python.sqfs").is_file(), "make dev-images")
SERVER = ["python3", "-u", "-c", r'''
import json,sys,time
inp,out=sys.stdin.buffer,sys.stdout.buffer
def encode(message):
    b=json.dumps(dict(message,jsonrpc="2.0"),ensure_ascii=False).encode()
    return b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\nContent-Length: %d\r\n\r\n"%len(b)+b
def send(**msg):out.write(encode(msg))
def get():
    h=inp.readline()
    assert h.startswith(b"Content-Length: ") and h.endswith(b"\r\n"),h
    assert inp.readline()==b"\r\n"
    return json.loads(inp.read(int(h.split(b":")[1])))
while True:
    m=get()
    i=m.get("id")
    method=m["method"]
    if method=="initialize":
        assert m["params"]["processId"] is None
        send(id=i,result={"capabilities":{}})
    elif method=="initialized":pass
    elif method=="shutdown":send(id=i,result=None)
    elif method=="exit":break
    elif method=="stop": time.sleep(20)
    elif method=="oversize":out.write(b"Content-Length: 899999999\r\n\r\n")
    elif method=="duplicate":out.write(b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}")
    elif method=="char":out.write(b"Content-Length: 2\r\nContent-Type: application/json; charset=utf16\r\n\r\n{}")
    elif method=="partial":out.write(b"Content-Length: 49\r\n\r\n{"); break
    elif method=="bad":send(id="wrong",result=None)
    elif method=="oops":send(id=i,error=dict(code=-32601,message="unknown",data="x"))
    elif method=="fork":
        out.write(encode(dict(id=i,result="first"))+encode(dict(method="later",params={"payload":"🧭"})))
    elif method=="callbacks":
        out.write(encode(dict(id=9,method="workspace/configuration",params={"items":[{},{}]}))+
                  encode(dict(id="2",method="workspace/applyEdit",params={"edit":{}}))+
                  encode(dict(id=10,method="custom"))+encode(dict(id=11,method="workspace/workspaceFolders")))
        expected=get(),get(),get(),get()
        assert expected[0]["result"]==[None,None] and not expected[1]["result"]["applied"]
        assert expected[2]["error"]["code"]==-32601 and expected[3]["result"][0]["uri"]=="file:///workspace"
        send(id=i,result="ok")
    elif method=="slow":
        for byte in encode(dict(id=i,result="✔")):
            out.write(bytes([byte]));time.sleep(.0002)
    elif method=="large":
        sys.stderr.buffer.write(b"z"*400000)
        send(id=i,result=m["params"]["payload"])
    else:send(id=i,result=m.get("params"))
''']


class Framed(unittest.TestCase):
    def test_guest_lines_and_bytes(self):
        for transport in ("pipe", "shared"):
            with self.subTest(transport=transport), Box(transport=transport) as vm:
                with vm.popen("printf 'first\\r\\nnext\\n'; head -c 8193 /dev/zero; printf '\\ndone'") as p:
                    with self.assertRaises(TypeError):
                        p.io(readline=1)
                    self.assertEqual(p.io(readline=True, wait_ms=1000).stdout, b"first\r\n")
                    vm.mark()
                    self.assertEqual(p.io(readline=True, limit=1, wait_ms=1000).stdout, b"n")
                    vm.rewind()
                    self.assertEqual(p.io(readline=True, wait_ms=1000).stdout, b"next\n")
                    pieces = []
                    while not pieces or not pieces[-1].endswith(b"\n"):
                        r = p.io(readline=True, wait_ms=1000)
                        self.assertTrue(0 < len(r.stdout) <= 4096)
                        pieces.append(r.stdout)
                    self.assertEqual(b"".join(pieces), b"\0"*8193 + b"\n")
                    self.assertEqual(p.communicate().stdout, b"done")

    def test_workspace_uris(self):
        self.assertEqual(workspace_uri("a b/☃#x.ts"), "file:///workspace/a%20b/%E2%98%83%23x.ts")
        for path in (".", "..", "a/../c", "/host", "a//b", "c\0", None):
            with self.assertRaises(ValueError):
                workspace_uri(path)

    @PYTHON
    def test_session_callbacks_and_inflight_notifications(self):
        with Box("python", memory=128) as vm, vm.lsp(SERVER) as s:
            self.assertEqual(s.request("callbacks"), "ok")
            self.assertEqual(len(s.events), 4)
            self.assertEqual(s.request("slow"), "✔")
            self.assertEqual(s.request("fork"), "first")
            self.assertEqual(s.events, [])
            with vm.fork() as child, child.attach_lsp(s.id) as c:
                for handle in c, s:
                    self.assertEqual(handle.wait_for("later")["payload"], "🧭")
                    with self.assertRaises(TimeoutError):
                        handle.wait_for("later", timeout_ms=25)
                    with self.assertRaises(LanguageServerError) as fail:
                        handle.request("oops")
                    self.assertEqual((fail.exception.code, fail.exception.data), (-32601, "x"))
                    payload = "🧭\u03c0\n" * 100000
                    self.assertEqual(handle.request("large", {"payload":payload}), payload)
                    self.assertEqual(handle.stderr, b"z"*65536)
                    self.assertEqual(handle.shutdown().code, 0)
                    self.assertFalse(handle.vm.processes())

    @PYTHON
    def test_error_bounds_and_cleanup(self):
        with Box("python", memory=128) as vm:
            for method, exc in (("bad", ProtocolError), ("char", ProtocolError), ("duplicate", ProtocolError),
                                ("partial", EOFError), ("oversize", OverflowError), ("stop", TimeoutError)):
                with self.subTest(method=method), vm.lsp(SERVER, max_bytes=2048) as s:
                    with self.assertRaises(OverflowError):
                        s.request("large", {"payload":"x"*4096})
                    self.assertEqual(s.request("callbacks"), "ok")
                    with self.assertRaises(exc):
                        s.request(method, timeout_ms=1000 if method != "stop" else 60)
                    self.assertEqual(vm.processes(), [])
                self.assertEqual(vm.checked("exec", cmd="printf alive")["stdout"], "alive")


@unittest.skipUnless(SMP, "make smp")
class Editors(unittest.TestCase):
    def project(self, project, kernel=None):
        with Box(project.image, cpus=2, memory=512, kernel=kernel) as vm:
            project.install(vm)
            with project.start(vm) as s:
                s.open_document(project.file, project.language)
                project.hover(s)
                project.check_navigation(s)
                project.diagnose(s)
                vm.mark()
                name = "lsp-" + uuid.uuid4().hex
                vm.snapshot(name)
                try:
                    with vm.fork() as child, child.attach_lsp(s.id) as branch:
                        project.change(branch)
                    project.diagnose(s)
                    project.change(s)
                    vm.rewind()
                    project.diagnose(s)
                    vm.unmark()
                    vm.restore(name)
                    restored = vm.attach_lsp(s.id)
                    project.diagnose(restored)
                    project.change(restored)
                    if project == GO:
                        self.assertEqual(restored.shutdown().code, 0)
                    else:
                        # Preserve the unmodified server's status. Microsoft
                        # TypeScript #64742 affects shutdown/exit on v7.1.2.
                        result = restored.shutdown()
                        if result.code:
                            self.assertEqual(result.code, 1)
                            self.assertTrue(b"handling method 'exit': EOF" in result.stdout or
                                            b"context canceled" in result.stderr, result)
                finally:
                    vm.delete(name)
            self.assertEqual(vm.processes(), [])
            self.assertEqual(vm.checked("exec", cmd="grep ^oom_kill /proc/vmstat")["stdout"], "oom_kill 0\n")

    @unittest.skipUnless((ROOT / "build/typescript.sqfs").is_file(), "make build/typescript.sqfs")
    def test_typescript(self):
        self.project(TYPESCRIPT)
        if (ROOT / "build/kernels/ubuntu/initrd").is_file():
            self.project(TYPESCRIPT, "ubuntu")

    @unittest.skipUnless((ROOT / "build/guest-gopls").is_file() and (ROOT / "build/golang.sqfs").is_file(),
                         "make build/guest-gopls dev-images")
    def test_go(self):
        self.project(GO)


@PYTHON
class AsyncEditors(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip(self):
        async with AsyncBox("python", memory=128) as vm, await vm.lsp(SERVER) as s:
            self.assertEqual(await s.request("fork"), "first")
            async with await vm.fork() as child, await child.attach_lsp(s.id) as branch:
                self.assertEqual(await branch.wait_for("later"), {"payload":"🧭"})
                self.assertEqual(await branch.request("callbacks"), "ok")
                self.assertEqual((await branch.shutdown()).code, 0)
            self.assertEqual(await s.wait_for("later"), {"payload":"🧭"})
            self.assertEqual((await s.shutdown()).code, 0)
