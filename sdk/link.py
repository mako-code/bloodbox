"""Private VM links and opt-in guest execution between tool calls."""
import socket
import sys
import threading


class Endpoint:
    """One-use endpoint, claimed by exactly one VM controller."""

    def __init__(self, sock, side):
        self._socket = sock
        self._side = side
        self._lock = threading.Lock()

    @property
    def side(self):
        return self._side

    @property
    def address(self):
        return f"10.77.0.{self.side}"

    @property
    def peer(self):
        if self.side > 2:
            raise ValueError("use Cluster.address(name) for a switched network")
        return f"10.77.0.{3 - self.side}"

    def _take(self):
        with self._lock:
            if self._socket.fileno() < 0:
                raise ValueError("private link endpoint already closed or in use")
            return self._socket.detach()

    def close(self):
        with self._lock:
            self._socket.close()


class Link:
    """An isolated Ethernet pair with no gateway. Pass left and right to two VMs.

    Closing the Link closes unused endpoints. Once claimed, each end belongs
    to its VM. Creating a branch never duplicates a live endpoint.
    """

    def __init__(self):
        if sys.platform != "linux":
            raise NotImplementedError("private Ethernet requires Linux KVM")
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.left = Endpoint(left, 1)
        self.right = Endpoint(right, 2)

    def close(self):
        """Close both ends that no VM has claimed."""
        self.left.close()
        self.right.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Runner:
    """Run short VM slices while a client uses a service in another VM.

    The default VM mode stays quiescent between requests. A system console
    captures its most recent 1 MiB here while this context is active.
    """

    def __init__(self, vm, slice_ms, *, continuous=False):
        if type(slice_ms) is not int or not 1 <= slice_ms <= 1000:
            raise ValueError("use a guest time slice of 1-1000 ms")
        self.vm = vm
        self.slice_ms = slice_ms
        self._stop = threading.Event()
        self._thread = None if continuous else threading.Thread(
            target=self._serve, daemon=True, name="bloodbox-run")
        self._error = None
        self._bytes = bytearray()
        self._lock = threading.Lock()
        self.dropped_bytes = 0

    def read(self):
        """Consume any raw serial output captured since the last read."""
        with self._lock:
            data = bytes(self._bytes)
            self._bytes.clear()
            return data

    def _serve(self):
        vm = self.vm
        try:
            while not self._stop.is_set():
                if not vm._lock.acquire(timeout=0.005):
                    continue
                try:
                    if self._stop.is_set():
                        return
                    if vm.system:
                        result = vm.console(wait_ms=self.slice_ms)
                        with self._lock:
                            self._bytes.extend(result.data)
                            extra = len(self._bytes) - (1 << 20)
                            if extra > 0:
                                self.dropped_bytes += extra
                                del self._bytes[:extra]
                        if not result.running:
                            return
                    else:
                        vm.advance(self.slice_ms)
                finally:
                    vm._lock.release()
                # Give queued foreground tools a chance to acquire the lock.
                self._stop.wait(0.0002)
        except Exception as exc:
            self._error = exc

    def __enter__(self):
        with self.vm._lock:
            if self.vm._runner is not None or self.vm._attempt_active or self._stop.is_set():
                raise ValueError("use one background runner per VM, outside a transaction")
            if self.vm.info()["state"] != "ready":
                raise ValueError("a ready VM is required")
            if self._thread is not None:
                self._thread.start()
            self.vm._runner = self
        return self

    def close(self):
        """Stop running the VM between calls."""
        self._stop.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join()
        with self.vm._lock:
            if self.vm._runner is self:
                self.vm._runner = None
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    def __exit__(self, kind, value, tb):
        try:
            self.close()
        except BaseException as exc:
            if value is None:
                raise
            value.add_note(f"background guest failed: {exc}")
