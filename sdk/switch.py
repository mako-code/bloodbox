"""An isolated Ethernet switch and a quiescent cut through its message queues.

Two nodes use a direct socket pair and have no relay thread. Larger groups
use one private datagram pair per node. The fixed hardware addresses select
the ports. No host interfaces, port bindings, IP parsing or forwarding.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import select
import socket
import threading

from .link import Endpoint


# The Linux x86-64 ABI. Older Python builds omit the symbolic constant.
_PEEK_OFF = getattr(socket, "SO_PEEK_OFF", 42)
_DONTWAIT = socket.MSG_DONTWAIT
_CAPACITY = 1024 * 1024
_MAX_FRAME = 9018  # MTU 9000 plus Ethernet header and one 802.1Q tag
_BURST = 32


def _peek(sock):
    # All writers and readers must be stopped before inspecting a queue.
    # Advancing the peek cursor leaves the original socket data in place.
    before = sock.getsockopt(socket.SOL_SOCKET, _PEEK_OFF)
    sock.setsockopt(socket.SOL_SOCKET, _PEEK_OFF, 0)
    frames = []
    total = 0
    try:
        while True:
            try:
                frame = sock.recv(_MAX_FRAME + 1, socket.MSG_PEEK | _DONTWAIT)
            except BlockingIOError:
                return tuple(frames)
            total += len(frame)
            if not 14 <= len(frame) <= _MAX_FRAME or total > 2 * _CAPACITY + _MAX_FRAME:
                raise RuntimeError("invalid private Ethernet queue")
            frames.append(frame)
    finally:
        sock.setsockopt(socket.SOL_SOCKET, _PEEK_OFF, before)


def _drain(sock):
    while True:
        try:
            sock.recv(1, _DONTWAIT)
        except BlockingIOError:
            return


def _write(sock, frame):
    if sock.send(frame, _DONTWAIT) != len(frame):
        raise RuntimeError("short private Ethernet write")


@dataclass(frozen=True)
class Queues:
    incoming: tuple
    outgoing: tuple
    pending: tuple
    forwarded: int
    dropped: int

    @property
    def packets(self):
        return (sum(map(len, self.incoming)) + sum(map(len, self.outgoing))
                + sum(len(ports) for _, ports in self.pending))

    @property
    def bytes(self):
        return (sum(len(frame) for queues in (self.incoming, self.outgoing)
                    for port in queues for frame in port)
                + sum(len(frame) * len(ports) for frame, ports in self.pending))


class Switch:
    def __init__(self, size):
        if type(size) is not int or not 2 <= size <= 32:
            raise ValueError("use a private network of 2-32 VMs")
        self.size = size
        self._stop = False
        self._gate = threading.Lock()
        self._error = None
        self._forwarded = self._dropped = 0
        self._thread = None
        self._pending = [(b"", ())] * size
        self._resources = ExitStack()
        self._machines = []
        self._ports = []
        try:
            if size == 2:
                self._machines = list(self._pair())
            else:
                for _ in range(size):
                    machine, port = self._pair()
                    self._machines.append(machine)
                    self._ports.append(port)
                self._indices = {port.fileno(): i for i, port in enumerate(self._ports)}
                self._mac = tuple(b"\x02\xbb\0\0\0" + bytes([i + 3]) for i in range(size))
                self._dest = {addr: (i,) for i, addr in enumerate(self._mac)}
                self._flood = tuple(tuple(j for j in range(size) if i != j) for i in range(size))
                self._reader, self._writer = self._pair()
                self._thread = threading.Thread(target=self._route, daemon=True, name="bloodbox-switch")
                self._thread.start()
        except BaseException:
            self._resources.close()
            raise

    def _pair(self):
        pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        for sock in pair:
            self._resources.enter_context(sock)
        for sock in pair:
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _CAPACITY)
        return pair

    def endpoint(self, i):
        return Endpoint(self._machines[i].dup(), i + (1 if self.size == 2 else 3))

    def _wake(self):
        if self._thread is not None:
            try:
                self._writer.send(b"\0")
            except BlockingIOError:
                pass  # a wakeup is already pending

    def _send(self, i, frame, destinations):
        blocked = []
        for port in destinations:
            try:
                _write(self._ports[port], frame)
            except BlockingIOError:
                blocked.append(port)
            else:
                self._forwarded += 1
        self._pending[i] = (frame, tuple(blocked)) if blocked else (b"", ())
        return not blocked

    def _receive(self, i):
        # Do not consume a new frame while its predecessor is waiting.
        # Backpressure propagates from a full receive queue to the original
        # sender's virtio ring. Other ingress ports remain independent.
        incoming = self._ports[i]
        for _ in range(_BURST):
            try:
                frame = incoming.recv(_MAX_FRAME + 1)
            except BlockingIOError:
                break
            if not 14 <= len(frame) <= _MAX_FRAME or frame[6:12] != self._mac[i]:
                self._dropped += 1
                continue
            destinations = self._flood[i] if frame[0] & 1 else self._dest.get(frame[:6])
            if not destinations or destinations == (i,):
                self._dropped += 1
            elif not self._send(i, frame, destinations):
                break

    def _route(self):
        try:
            while True:
                poll = select.poll()
                poll.register(self._reader, select.POLLIN)
                with self._gate:
                    if self._stop:
                        return
                    wanted = [0 if dest else select.POLLIN for _, dest in self._pending]
                    for _, dest in self._pending:
                        for i in dest:
                            wanted[i] |= select.POLLOUT
                    for port, events in zip(self._ports, wanted):
                        if events:
                            poll.register(port, events)
                events = poll.poll()
                with self._gate:
                    if self._stop:
                        return
                    writable = set()
                    for fd, bits in events:
                        if bits & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                            raise RuntimeError("lost a private switch port")
                        if fd == self._reader.fileno():
                            _drain(self._reader)
                            continue
                        i = self._indices[fd]
                        if bits & select.POLLOUT:
                            writable.add(i)
                        if bits & select.POLLIN and not self._pending[i][1]:
                            self._receive(i)
                    if writable:
                        for i, (frame, dest) in enumerate(self._pending):
                            if not writable.isdisjoint(dest):
                                self._send(i, frame, dest)
        except BaseException as exc:
            with self._gate:
                self._error = exc

    @contextmanager
    def stopped(self):
        with self._gate:
            if self._stop:
                raise RuntimeError("closed private network")
            if self._error is not None:
                raise RuntimeError("private switch stopped") from self._error
            yield

    def capture(self):
        """Only under stopped(), with every VM quiescent."""
        return Queues(tuple(map(_peek, self._machines)), tuple(map(_peek, self._ports)),
                      tuple(self._pending), self._forwarded, self._dropped)

    def restore(self, queues):
        """Only under stopped(), before any VM starts running again."""
        for sock in self._machines + self._ports:
            _drain(sock)
        writers = self._ports or self._machines[::-1]
        for sock, frames in zip(writers, queues.incoming, strict=True):
            for frame in frames:
                _write(sock, frame)
        if self._ports:
            for sock, frames in zip(self._machines, queues.outgoing, strict=True):
                for frame in frames:
                    _write(sock, frame)
        self._pending = list(queues.pending)
        self._forwarded, self._dropped = queues.forwarded, queues.dropped
        self._wake()

    def close(self):
        with self._gate:
            if self._stop:
                return
            self._stop = True
            self._wake()
        if self._thread is not None:
            self._thread.join()
        self._resources.close()
