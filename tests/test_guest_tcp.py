"""Guest-only TCP readiness, response prefixes and reset behavior."""
import unittest
from uuid import uuid4

from bloodbox import Box, ROOT, System, ToolError, Volume


ALPINE = ROOT / "build/systems/alpine.ext4"
SERVER = ["python3", "-c", r"""
import socket, struct
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
s.bind(("127.0.0.1", 6017))
s.listen(16)
while True:
    c, peer = s.accept()
    with c:
        mode = c.recv(1)
        if mode == b'P':
            with socket.socket() as other:
                other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                other.bind(peer)
                other.listen()
                c.sendall(b"ok")
        elif mode == b'R':
            c.sendall(b'hello world'*1024)
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        elif mode == b'F':
            c.sendall(b"end")
"""]


class TCP(unittest.TestCase):
    @unittest.skipUnless(ALPINE.is_file() and (ROOT/"build/vmlinux-system").is_file(), "make systems")
    def test_self_connect_is_not_readiness(self):
        # Deliberately constrain ephemeral ports in a disposable guest. No
        # listener exists. Matching the two endpoints must never succeed.
        volume = Volume.import_raw("loop-" + uuid4().hex, ALPINE)
        self.addCleanup(volume.delete)
        with System(volume, kernel=None, port="agent") as vm:
            vm.wait_agent()
            self.assertTrue(vm.shell("echo 42000 42003 >/proc/sys/net/ipv4/ip_local_port_range")["ok"])
            for port in range(42000,42004):
                for _ in range(16):
                    with self.assertRaises(TimeoutError):
                        vm.wait_port(port, timeout_ms=3)
                with self.assertRaises(TimeoutError):
                    vm.connect(port, timeout_ms=10)
                r = vm.tcp_bytes(port, b"hello", timeout_ms=10)
                self.assertEqual((r["code"],r["stdout"]), (124,b""))
            self.assertEqual(vm.connections(), [])

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
    def test_keep_progress_and_error_through_rewind(self):
        for cpus in (1, 4):
            if cpus > 1 and not (ROOT/"build/vmlinux-smp").exists():
                continue
            with self.subTest(cpus=cpus), Box("python", cpus=cpus, memory=192) as vm, vm.popen(SERVER):
                with vm.connect(6017) as c:
                    c.sendall(b"P")
                    self.assertEqual(c.readexactly(2), b"ok")
                with vm.connect(6017) as c:
                    c.sendall(b"R")
                    vm.checked("exec", cmd="sleep .04")
                    r = vm.call("stream", connection=c.id, stdin="x", limit=2048, wait_ms=500)
                    self.assertTrue(r["ok"], r["stderr"])
                    self.assertFalse(r["read_eof"])
                    expected = b"hello world"*1024
                    self.assertEqual(r["stdout"].encode(), expected[:2048])
                    vm.mark()
                    for i in range(2):
                        if i:
                            vm.rewind()
                        self.assertEqual(c.readexactly(len(expected)-2048), expected[2048:])
                        errors = []
                        for _ in range(3):
                            with self.assertRaises(ToolError) as err:
                                c.recv()
                            errors.append(err.exception.result["stderr"])
                        self.assertTrue(errors[0])
                        self.assertEqual(len(set(errors)), 1)
                        data = vm.connections()[0]
                        self.assertFalse(data["read_eof"])
                        self.assertEqual(data["received"], len(expected))
                    vm.unmark()
                self.assertEqual(vm.connections(), [])
                # A normal FIN must still be a clean EOF.
                with vm.connect(6017) as c:
                    c.sendall(b"F")
                    self.assertEqual(c.readexactly(3), b"end")
                    self.assertEqual(c.recv(), b"")
                oversized = vm.tcp_bytes(6017, b"R"+bytes(262144))
                self.assertIn("262144", oversized["error"])
                self.assertEqual(oversized["stdout"], b"")
                r = vm.tcp_bytes(6017, b"R"+bytes(262143))
                self.assertFalse(r["ok"])
                self.assertFalse(r["timed_out"])
                self.assertEqual(r["stdout"], b"hello world"*1024)
