"""Coordinate agents and full-system VMs on one private Ethernet segment."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import re
import sys
import threading
import time

from .switch import Switch


class Cluster:
    """A fixed-size set of Linux VMs sharing a private, checkpointable network.

    The cluster owns member lifetimes. Add all members before taking a
    checkpoint. Operations on a member use the ordinary Box/System API.
    """

    def __init__(self, size=2, *, workers=4):
        if sys.platform != "linux":
            raise NotImplementedError("private clusters require Linux KVM")
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError("use 1-32 checkpoint workers")
        self._wire = Switch(size)
        self._workers = min(size, workers)
        self._nodes = {}
        self._lock = threading.RLock()
        self._point = None
        self._attempt = self._closed = False

    @property
    def size(self):
        """The number of members this cluster was created for."""
        return self._wire.size

    @property
    def names(self):
        """The names of the members in the order of their addresses."""
        with self._lock:
            return tuple(self._nodes)

    def _open(self):
        if self._closed:
            raise RuntimeError("cluster is closed")

    def __getitem__(self, name):
        with self._lock:
            self._open()
            return self._nodes[name]

    def address(self, name):
        """Return the address of a member in the private network."""
        return f"10.77.0.{self[name].link_side}"

    def add(self, name, image="alpine", **options):
        """Start an agent guest. The address follows insertion order."""
        from bloodbox import Box
        return self._add(name, Box, image, options)

    def system(self, name, disk, **options):
        """Start a full-system guest. Configure eth0 in the guest."""
        from bloodbox import System
        return self._add(name, System, disk, options)

    def _add(self, name, cls, source, options):
        with self._lock:
            self._open()
            i = len(self._nodes)
            if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name)
                    or name in self._nodes or i >= self.size):
                raise ValueError("use a unique node name and a free cluster port")
            if "link" in options or any(key.startswith("_") for key in options):
                raise ValueError("the cluster assigns each member's link")
            endpoint = self._wire.endpoint(i)
            try:
                vm = cls(source, link=endpoint, **options)
                try:
                    state = vm.info()
                    if not state["network"] or state["link_side"] != endpoint.side:
                        raise RuntimeError("could not connect the new VM")
                except BaseException:
                    vm.close()
                    raise
                self._nodes[name] = vm
                return vm
            finally:
                endpoint.close()

    @contextmanager
    def keep_running(self, *names, slice_ms=10):
        """Advance selected guests (all by default). Yields their Runners."""
        with ExitStack() as stack:
            with self._lock:
                self._open()
                names = names or tuple(self._nodes)
                if len(names) != len(set(names)) or not names:
                    raise ValueError("select distinct active members")
                runs = {name: stack.enter_context(self[name].keep_running(slice_ms=slice_ms))
                        for name in names}
            yield runs

    @contextmanager
    def foreground(self, name, *, slice_ms=10):
        """Yield one VM for synchronous work while all its peers make progress.

        A completed write may still need TCP acknowledgements and CPU time
        on the sender before a reader in another guest can see the bytes.
        """
        with ExitStack() as stack:
            with self._lock:
                vm = self[name]
                peers = tuple(other for other in self._nodes if other != name)
                if peers:
                    stack.enter_context(self.keep_running(*peers, slice_ms=slice_ms))
            yield vm

    @contextmanager
    def _cut(self):
        # A controller is quiescent between RPCs, including its NIC worker.
        # Wait for each in-flight RPC, then fence the switch. No controller
        # can enter KVM while the group state and packets are being captured.
        with self._lock, ExitStack() as locks:
            self._open()
            if len(self._nodes) != self.size:
                raise ValueError("add all cluster members before taking a checkpoint")
            deadline = time.monotonic() + 5.0
            for name, vm in self._nodes.items():
                if not vm._lock.acquire(timeout=max(0, deadline - time.monotonic())):
                    raise TimeoutError(f"busy member {name}, finish its tool calls first")
                locks.callback(vm._lock.release)
                if vm.closed or vm._attempt_active or vm._probing or vm.info()["state"] != "ready":
                    raise ValueError(f"{name} must be ready and outside a local transaction")
            with self._wire.stopped():
                yield

    def network(self):
        """Queued deliveries and switch counters at a coordinated stop."""
        with self._cut():
            return self._describe(self._wire.capture())

    def _parallel(self, call, *, rollback=None):
        """One RPC per locked member. Drain all started work before releasing any lock."""
        done = {}
        gate = threading.Lock()

        def invoke(name, vm):
            result = call(name, vm)
            with gate:
                done[name] = result

        try:
            if self._workers == 1:
                for name, vm in self._nodes.items():
                    invoke(name, vm)
            else:
                with ThreadPoolExecutor(max_workers=self._workers) as pool:
                    work = [pool.submit(invoke, name, vm) for name, vm in self._nodes.items()]
                    for future in work:
                        future.result()
            return {name: done[name] for name in self._nodes}
        except BaseException:
            if rollback:
                with ExitStack() as cleanup:
                    for name, result in done.items():
                        cleanup.callback(rollback, self._nodes[name], result)
            raise

    def _describe(self, queues):
        return dict(topology="pair" if self.size == 2 else "switch",
                    addresses={name: self.address(name) for name in self._nodes},
                    queued_packets=queues.packets, queued_bytes=queues.bytes,
                    forwarded=queues.forwarded, dropped=queues.dropped)

    def template(self, *, storage="memory"):
        """Capture CoW templates and pending frames, using memory or unlinked files."""
        with self._cut(), ExitStack() as stack:
            packets = self._wire.capture()
            seeds = self._parallel(lambda name, vm: vm._template_locked(storage=storage),
                                   rollback=lambda vm, seed: seed.close())
            for seed in seeds.values():
                stack.enter_context(seed)
            return ClusterTemplate(seeds, packets, stack.pop_all())

    def fork(self, *, storage="memory"):
        """Clone a complete cluster, retaining established flows."""
        with self.template(storage=storage) as seed:
            return seed.branch()

    def snapshot(self, name):
        """Publish a durable checkpoint of all members and in-flight frames."""
        from .cluster_store import save
        return save(self, name)

    @staticmethod
    def _checkpoint(vm, op):
        # Internal controller-only calls under all member locks. Public
        # calls cannot change a member's mark while a group owns it.
        vm._checked_locked(op)
        vm._cluster_mark = op != "unmark"

    @contextmanager
    def _changing(self):
        # A partial restore must never return a usable mixture of timelines.
        # Stop any background runners before releasing the member locks.
        discard = False
        with self._lock:
            try:
                with self._cut():
                    try:
                        yield
                    except BaseException:
                        discard = True
                        for vm in self._nodes.values():
                            if vm._runner is not None:
                                vm._runner._stop.set()
                        for vm in self._nodes.values():
                            vm._shutdown()
                        raise
            finally:
                if discard:
                    self.close()

    def mark(self):
        """Set a repeatable, in-place rollback point for this entire cluster."""
        with self._lock:
            if self._point is not None:
                raise ValueError("a cluster mark is already active")
            with self._cut():
                packets = self._wire.capture()
                # Roll back only marks that were actually created here.
                # A pre-existing mark on one member is left intact.
                self._parallel(lambda name, vm: self._checkpoint(vm, "mark"),
                               rollback=lambda vm, _: self._checkpoint(vm, "unmark"))
                self._point = packets
                return self._describe(packets)

    def _require_mark(self):
        self._open()
        if self._point is None or self._attempt:
            raise ValueError("use a cluster mark outside a managed attempt")

    def rewind(self):
        """Undo changes in all members and in both directions on every port."""
        with self._lock:
            self._require_mark()
            with self._changing():
                self._parallel(lambda name, vm: self._checkpoint(vm, "rewind"))
                self._wire.restore(self._point)
                return self._describe(self._point)

    def unmark(self):
        """Keep current changes and discard the cluster mark."""
        with self._lock:
            self._require_mark()
            with self._changing():
                self._parallel(lambda name, vm: self._checkpoint(vm, "unmark"))
                self._point = None

    @contextmanager
    def attempt(self):
        """Restore the whole cluster unless commit() is followed by clean exit.

        The controllers can keep running inside this block. As with individual
        marks, use a single transaction owner. Already published output and
        external effects are outside the rollback boundary.
        """
        from bloodbox import Attempt
        with self._lock:
            ticket = Attempt()
            self.mark()
            self._attempt = True
            keep = False
            try:
                yield ticket
                keep = ticket._commit
            finally:
                self._attempt = False
                try:
                    if not keep:
                        self.rewind()
                    self.unmark()
                except BaseException:
                    self.close()
                    raise

    def close(self):
        """End all members."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._point = None
            with ExitStack() as stack:
                stack.callback(self._wire.close)
                for vm in self._nodes.values():
                    stack.callback(vm.close)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class ClusterTemplate:
    """Reusable sealed member templates plus an immutable Ethernet queue snapshot."""

    def __init__(self, seeds, packets, resources):
        self._seeds = seeds
        self._packets = packets
        self._resources = resources
        self._lock = threading.Lock()

    @property
    def names(self):
        """The names of the members."""
        return tuple(self._seeds)

    @property
    def queued_packets(self):
        """The number of packets captured in the network."""
        return self._packets.packets

    @property
    def trained_pages(self):
        """Per-member RAM page counts used for branch preparation."""
        return {name: seed.trained_pages for name, seed in self._seeds.items()}

    def trained(self, exercise, *, precise=True, workers=4):
        """Learn page hints on a disposable copy of the complete cluster.

        The callback receives only the new group. Its VMs, network traffic
        and disk writes are discarded. The original packets stay queued
        for every subsequent branch. Exercise all members in the callback.
        """
        if type(precise) is not bool:
            raise ValueError("precise must be a boolean")
        with self._lock, ExitStack() as stack:
            if self._resources is None:
                raise RuntimeError("cluster template is closed")
            seeds = {name: stack.enter_context(seed._duplicate(hints=False))
                     for name, seed in self._seeds.items()}
            trained = ClusterTemplate(seeds, self._packets, stack.pop_all())
        try:
            with trained._branch(workers, precise) as trial:
                result = exercise(trial)
                with trial._cut():
                    for name, seed in seeds.items():
                        seed._capture(trial[name], result)
            return trained
        except BaseException:
            trained.close()
            raise

    def branch(self, *, workers=4):
        """Create an independent cluster with the same names, addresses and queues."""
        return self._branch(workers, None)

    def _branch(self, workers, trace):
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError("use 1-32 branch workers")
        with self._lock:
            if self._resources is None:
                raise RuntimeError("cluster template is closed")
            result = Cluster(len(self._seeds), workers=workers)

            def start(i, seed):
                endpoint = result._wire.endpoint(i)
                try:
                    if trace is not None:
                        return seed._branch(link=endpoint, trace=trace)
                    return seed.branch(link=endpoint)
                finally:
                    endpoint.close()

            # Wait out all branch attempts on failure, including successful
            # launches whose futures have not yet been consumed.
            futures = {}
            try:
                with ThreadPoolExecutor(max_workers=min(result.size, workers)) as pool:
                    for i, (name, seed) in enumerate(self._seeds.items()):
                        futures[name] = pool.submit(start, i, seed)
                result._nodes = {name: future.result() for name, future in futures.items()}
                with result._cut():
                    result._wire.restore(self._packets)
                return result
            except BaseException:
                result._nodes = {name: future.result() for name, future in futures.items()
                                 if not future.cancelled() and future.exception() is None}
                result.close()
                raise

    def close(self):
        """Prevent new branches. Existing ones continue."""
        with self._lock:
            if self._resources is not None:
                self._resources.close()
                self._resources = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
