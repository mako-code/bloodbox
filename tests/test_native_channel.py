"""Exercise the private native template transfer with real local descriptors."""
from contextlib import ExitStack
from pathlib import Path
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from bloodbox import _mac_options
from sdk.darwin import capture, give


class Peer:
    _probing = False
    image = "alpine"

    def __init__(self, stack, count=3):
        self._mac_templates, self.other = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._mac_templates.setblocking(False)
        stack.callback(self._mac_templates.close)
        stack.callback(self.other.close)
        self.count = count

    def _checked_locked(self, op):
        if op == "info":
            return dict(templates=True, cpus=4, mem_mib=512)
        if op == "template":
            return dict(fd_count=self.count)
        raise AssertionError(op)


class NativeTemplateChannel(unittest.TestCase):
    def files(self, stack, *, writable=False, count=3):
        path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        parts = []
        for n in range(count):
            f = path / str(n)
            f.write_bytes(bytes([n]))
            opened = stack.enter_context(f.open("r+b" if writable else "rb"))
            f.unlink()
            parts.append(opened.fileno())
        return parts

    def test_bad_reply(self):
        for case in ("tag", "length", "short", "missing", "extra", "type", "count", "writable"):
            with self.subTest(case=case), ExitStack() as stack:
                peer = Peer(stack, count={"type": 3.0, "count": 4}.get(case, 3))
                parts = self.files(stack, writable=case == "writable",
                                   count={"short": 2, "extra": 9}.get(case, 3))
                if case != "missing":
                    tag = {"tag": b"X", "length": b"TT"}.get(case, b"T")
                    socket.send_fds(peer.other, [tag], parts)
                with self.assertRaises((RuntimeError, BlockingIOError)):
                    capture(peer)
                self.assertIsNone(peer._mac_templates)
                with self.assertRaises(NotImplementedError):
                    capture(peer)

    def test_give(self):
        with ExitStack() as stack:
            peer = Peer(stack)
            files = self.files(stack)
            socket.send_fds(peer.other, [b"T"], files)
            made = capture(peer)
            for seed in (files, lambda: made):
                self.assertTrue(give(peer._mac_templates, seed))
                tag, got, _, _ = socket.recv_fds(peer.other, 1, 7)
                self.assertEqual((tag, [os.pread(fd, 1, 0) for fd in got]), (b"T", [b"\0", b"\1", b"\2"]))
                for fd in got:
                    os.close(fd)
            self.assertTrue(all(file.closed for file in made._parts))
            with self.assertRaises(ZeroDivisionError):
                give(peer._mac_templates, lambda: 1 // 0)
            peer.other.close()
            self.assertFalse(give(peer._mac_templates, files))

    def test_parts_are_independent(self):
        with ExitStack() as stack:
            peer = Peer(stack)
            files = self.files(stack, count=7)
            peer.count = 7
            socket.send_fds(peer.other, [b"T"], files)
            with capture(peer) as seed:
                self.assertEqual((seed.cpus, seed.memory, seed.storage), (4, 512, "file"))
                duplicate = seed._duplicate()
                self.addCleanup(duplicate.close)

        def create(image, checkpoints, _mac_seed):
            self.assertTrue(checkpoints)
            self.assertEqual(image, "alpine")
            self.assertEqual([os.pread(fd, 1, 0) for fd in _mac_seed],
                             [bytes([n]) for n in range(7)])
            args = _mac_options(image, None, None, None, 1, None, checkpoints, _mac_seed)
            self.assertEqual(args[2:], ["--checkpoints", "--from-template", "-", "alpine"])
            for fd in _mac_seed:
                self.assertFalse(os.get_inheritable(fd))
            return _mac_seed

        with patch("sdk.darwin.Box", side_effect=create):
            with self.assertRaises(ValueError):
                seed.branch()
            with duplicate:
                for _ in range(8):
                    used = duplicate.branch()
                    for fd in used:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
            with self.assertRaises(ValueError):
                duplicate.branch()


if __name__ == "__main__":
    unittest.main()
