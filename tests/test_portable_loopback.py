"""Loopback always means 127.0.0.1 inside the Linux guest."""
import os
import sys
import unittest
import uuid
from unittest.mock import patch

from bloodbox import Box, AsyncBox, ROOT, ToolError

PYTHON = unittest.skipUnless(os.environ.get("BLOODBOX_TEST_LARGE") == "1"
                             if sys.platform == "darwin" else (ROOT/"build/python.sqfs").is_file(),
                             "make dev-images")
SERVER = ["python3", "-u", "-c", """
import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 7113))
    s.listen()
    while True:
        conn, peer = s.accept()
        assert peer[0] == "127.0.0.1"
        try:
            with conn:
                conn.sendall(b"hello")
                while buf := conn.recv(65536):
                    conn.sendall(buf)
                conn.sendall(b"bye")
        except OSError:
            pass
"""]


class Loopback(unittest.TestCase):
    def test_refuse_old_mac_controller(self):
        with Box(transport="pipe") as vm:
            with (patch("bloodbox.DARWIN", True), patch.object(vm, "_loopback_checked", False),
                  patch.object(vm, "_exchange", return_value={"ok": True}) as wire):
                group = [dict(op="write", path="prefix", data="x"), dict(op="connections")]
                for f in (lambda: vm.connect(80), vm.connections, lambda: vm.tcp_bytes(80),
                          lambda: vm.wait_port(80), lambda: vm.batch(group)):
                    with self.assertRaises(NotImplementedError):
                        f()
                    wire.assert_called_once_with("info", {})
                    wire.reset_mock()
            self.assertTrue(vm.exec("test ! -e prefix")["ok"])

    def test_deadlines_and_idle_state(self):
        for image in ("alpine","ubuntu"):
            with self.subTest(image=image), Box(image) as vm:
                self.assertEqual(vm.connections(), [])
                for f in (vm.connect, vm.wait_port):
                    with self.assertRaises(TimeoutError):
                        f(7144, timeout_ms=35)
                result = vm.tcp(7144, timeout_ms=35)
                self.assertTrue(result["timed_out"] and not result["ok"])
                with self.assertRaises(ToolError):
                    vm.connection(5).io()
                vm.connection(5).close()
                self.assertEqual(vm.connections(), [])
                self.assertTrue(vm.exec("true")["ok"])

    @PYTHON
    def test_binary_and_http(self):
        with Box("python", memory=256) as vm:
            with vm.popen(SERVER):
                vm.wait_port(7113)
                msg = bytes(range(256))*512
                r = vm.tcp_bytes(7113, msg)
                self.assertTrue(r["ok"], r.get("error"))
                self.assertEqual(r["stdout"], b"hello"+msg+b"bye")
                r = vm.tcp(7113, "more", limit=3)
                self.assertTrue(r["stdout_truncated"])
                self.assertEqual(r["stdout"], "hel")
            vm.write("page", "hello guest")
            with vm.popen(["python3","-m","http.server","7114","--bind","127.0.0.1"]):
                vm.wait_port(7114)
                page = vm.http(7114, "/page")
                self.assertEqual((page.status,page.body), (200,b"hello guest"))
                self.assertEqual(vm.http(7114, "/missing").status, 404)

    @PYTHON
    def test_restore_with_partly_consumed_data(self):
        name = "tcp-"+uuid.uuid4().hex
        with Box("python", memory=256, checkpoints=True) as vm, vm.popen(SERVER):
            c = vm.connect(7113)
            self.assertEqual(c.readexactly(2), b"he")
            vm.mark()
            self.assertEqual(c.readexactly(3), b"llo")
            c.close()
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.connections(), [dict(connection=c.id,port=7113,sent=0,received=2,
                                                     read_eof=False,write_closed=False)])
            vm.snapshot(name)
            try:
                with vm.fork() as child:
                    self.check(child, c.id, b"\0branch\xfe")
                self.check(vm, c.id, b"parent")
                vm.restore(name)
                self.check(vm, c.id, b"restored")
            finally:
                vm.call("delete", name=name)

    def check(self, vm, ident, data):
        with vm.connection(ident) as c:
            self.assertEqual(c.readexactly(3), b"llo")
            self.assertEqual(c.sendall(data), len(data))
            c.shutdown_write()
            self.assertEqual(c.readexactly(len(data)+3), data+b"bye")
            self.assertEqual(c.recv(), b"")
            self.assertTrue(vm.connections()[0]["write_closed"])
        self.assertEqual(vm.connections(), [])


class AsyncLoopback(unittest.IsolatedAsyncioTestCase):
    @PYTHON
    async def test_echo(self):
        async with AsyncBox("python", memory=256) as vm, await vm.popen(SERVER):
            async with await vm.connect(7113) as c:
                self.assertEqual(await c.readexactly(5), b"hello")
                self.assertEqual(await c.sendall(b"x"), 1)
                self.assertEqual(await c.recv(1), b"x")
            self.assertEqual(await vm.connections(), [])
