"""Atomic, same-host publication of a set of trusted Linux VM checkpoints."""
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import tempfile

from .cluster import ClusterTemplate
from .storage import NAME, Snapshot, _check, _name, _storage
from .switch import Queues, _CAPACITY, _MAX_FRAME

_HEADER = struct.Struct("!8sBQQ")
_LENGTH = struct.Struct("!H")
_MASK = struct.Struct("!I")
_MANIFEST = "manifest.json"
_FRAMES = "network"
_META_LIMIT = 256 << 10


@contextmanager
def _directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        _check(os.fstat(fd), stat.S_ISDIR)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _inventory(exclusive=False):
    # Publication and deletion are short exclusive operations. Restores
    # retain a shared lock until every member has opened its own backing file.
    with _directory(_storage()) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd


@contextmanager
def _private(path, *, create=False):
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL) if create else os.O_RDONLY
    fd = os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb" if create else "rb") as file:
        _check(os.fstat(file.fileno()), stat.S_ISREG)
        yield file
        if create:
            file.flush()
            os.fdatasync(file.fileno())


def _write_network(path, state):
    size = len(state.incoming)
    check = hashlib.sha256()
    with _private(path, create=True) as file:
        def emit(data):
            check.update(data)
            file.write(data)

        emit(_HEADER.pack(b"BBLINK01", size, state.forwarded, state.dropped))
        for port in state.incoming + state.outgoing:
            for frame in port:
                emit(_LENGTH.pack(len(frame)))
                emit(frame)
            emit(_LENGTH.pack(0))
        for frame, ports in state.pending:
            emit(_MASK.pack(sum(1 << i for i in ports)))
            if ports:
                emit(_LENGTH.pack(len(frame)))
                emit(frame)
    return check.hexdigest()


def _read_network(path, size, expected):
    check = hashlib.sha256()
    with _private(path) as file:
        def take(n):
            data = file.read(n)
            if len(data) != n:
                raise ValueError("short cluster network checkpoint")
            check.update(data)
            return data

        def packet(n):
            if not 14 <= n <= _MAX_FRAME:
                raise ValueError("invalid cluster packet size")
            return take(n)

        def queue():
            total = 0
            frames = []
            while True:
                n, = _LENGTH.unpack(take(2))
                if not n:
                    return tuple(frames)
                total += n
                if total > 2 * _CAPACITY + _MAX_FRAME:
                    raise ValueError("cluster queue is too large")
                frames.append(packet(n))

        magic, count, forwarded, dropped = _HEADER.unpack(take(_HEADER.size))
        if magic != b"BBLINK01" or count != size:
            raise ValueError("wrong network checkpoint version or size")
        incoming = tuple(queue() for _ in range(size))
        outgoing = tuple(queue() for _ in range(size)) if size > 2 else ()
        pending = []
        for i in range(size):
            mask, = _MASK.unpack(take(4))
            if mask >= 1 << size or mask & (1 << i) or (size == 2 and mask):
                raise ValueError("invalid pending network destinations")
            frame = packet(_LENGTH.unpack(take(2))[0]) if mask else b""
            pending.append((frame, tuple(i for i in range(size) if mask & (1 << i))))
        if file.read(1) or check.hexdigest() != expected:
            raise ValueError("network checkpoint checksum mismatch")
    return Queues(incoming, outgoing, tuple(pending), forwarded, dropped)


@dataclass(frozen=True)
class _Node:
    name: str
    machine: Snapshot
    clock: str
    boot_args: str
    prefetch: bool
    observe: bool
    size: int

    def branch(self, *, link):
        from bloodbox import Box, System
        m = self.machine
        params = dict(memory=m.memory, cpus=m.cpus, kernel=m.kernel, link=link, _link_side=m.link_side,
                      _cluster=True, snapshot=m.name, clock=self.clock, prefetch=self.prefetch)
        if m.system:
            vm = System(m.volume, drives=m.drives, boot_args=self.boot_args, **params)
        else:
            vm = Box(m.image, volume=m.volume, workspace=m.workspace, observe=self.observe, **params)
        try:
            if vm.info()["state"] != "ready":
                raise RuntimeError("cluster member failed to restore")
            return vm
        except BaseException:
            vm.close()
            raise


def _capture(vm, name, destination, stage):
    profile = Snapshot(vm.image, destination.name, vm.memory, vm.cpus, vm.workspace,
                       vm.volume, vm.docker, vm.kernel, vm.system, vm.link_side, vm.drives)
    nonce = secrets.token_hex(16)
    path = _storage() / (".saving-" + nonce)
    target = stage / f"node-{vm.link_side}.bb"
    # Stage in the VMM without publishing an independent single-VM snapshot.
    vm._checked_locked("stage", name=nonce, durable=False)
    try:
        path.rename(target)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return _Node(name, profile, vm.clock, vm.boot_args, vm.prefetch, vm.observe, target.stat().st_size)


def _unused(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(path)


def save(cluster, name):
    destination = ClusterSnapshot(name)
    final = destination._path()
    _unused(final)
    stage = Path(tempfile.mkdtemp(dir=_storage(), prefix=".cluster-saving-"))
    try:
        with cluster._cut():
            network = cluster._wire.capture()
            entries = cluster._parallel(lambda label, vm: _capture(vm, label, destination, stage))
            nodes = list(entries.values())
        # No member or switch locks are held while waiting for storage.
        for node in nodes:
            with _private(stage / f"node-{node.machine.link_side}.bb") as file:
                os.fdatasync(file.fileno())
        metadata = dict(format="bloodbox-cluster-1", nodes=[asdict(n) for n in nodes],
                        network_sha256=_write_network(stage / _FRAMES, network))
        raw = json.dumps(metadata, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > _META_LIMIT:
            raise ValueError("cluster metadata exceeds limit")
        with _private(stage / _MANIFEST, create=True) as file:
            file.write(raw)
        with _directory(stage) as fd:
            os.fsync(fd)
        with _inventory(exclusive=True) as root:
            _unused(final)
            stage.rename(final)
            stage = None
            os.fsync(root)
        return destination
    finally:
        if stage is not None:
            shutil.rmtree(stage)


@dataclass(frozen=True)
class ClusterSnapshot:
    """A private named cluster directory. Use only trusted state from this host."""
    name: str

    def __post_init__(self):
        _name(self.name)

    def _path(self):
        return _storage() / ("cluster." + self.name)

    @classmethod
    def list(cls):
        """List all saved clusters."""
        with _inventory():
            return [cls(m[1]) for path in sorted(_storage().iterdir())
                    if (m := re.fullmatch(rf"cluster\.({NAME})", path.name))
                    and stat.S_ISDIR(path.lstat().st_mode)]

    def _load(self):
        path = self._path()
        _check(path.lstat(), stat.S_ISDIR)
        with _private(path / _MANIFEST) as file:
            raw = file.read(_META_LIMIT + 1)
        if len(raw) > _META_LIMIT:
            raise ValueError("oversized cluster manifest")
        meta = json.loads(raw)
        rows = meta["nodes"]
        if meta["format"] != "bloodbox-cluster-1" or not isinstance(rows, list) or not 2 <= len(rows) <= 32:
            raise ValueError("invalid cluster manifest")
        nodes = {}
        entries = {_MANIFEST, _FRAMES}
        for i, row in enumerate(rows):
            descriptor = row.pop("machine")
            descriptor["drives"] = tuple(descriptor["drives"])
            machine = Snapshot(**descriptor)
            node = _Node(machine=machine, **row)
            side = i + (1 if len(rows) == 2 else 3)
            if (_name(node.name) in nodes or machine.name != self.name or machine.link_side != side
                    or node.clock not in ("active", "wall") or type(node.prefetch) is not bool
                    or type(node.observe) is not bool or not isinstance(node.boot_args, str)
                    or len(node.boot_args.encode()) > 768 or "\0" in node.boot_args):
                raise ValueError("invalid member configuration")
            filename = f"node-{side}.bb"
            info = (path / filename).lstat()
            _check(info, stat.S_ISREG)
            if type(node.size) is not int or node.size != info.st_size:
                raise ValueError("truncated member checkpoint")
            entries.add(filename)
            nodes[node.name] = node
        if set(os.listdir(path)) != entries:
            raise ValueError("unexpected files in cluster checkpoint")
        return nodes, _read_network(path / _FRAMES, len(rows), meta["network_sha256"])

    def info(self):
        """Return the members, sizes and network of the saved cluster."""
        with _inventory():
            nodes, network = self._load()
            sizes = [item.lstat() for item in self._path().iterdir()]
            return dict(name=self.name, nodes=list(nodes),
                        addresses={label: f"10.77.0.{n.machine.link_side}" for label, n in nodes.items()},
                        bytes=sum(s.st_size for s in sizes), allocated_bytes=sum(s.st_blocks*512 for s in sizes),
                        queued_packets=network.packets, queued_bytes=network.bytes)

    def branch(self, *, workers=4):
        """Open all member files and restore the switch before exposing any guest."""
        with _inventory():
            nodes, packets = self._load()
            with ClusterTemplate(nodes, packets, ExitStack()) as template:
                return template.branch(workers=workers)

    def delete(self):
        """Remove the published name. Already-open clones remain independent."""
        with _inventory(exclusive=True) as root:
            self._load()
            retired = _storage() / (".cluster-deleting-" + secrets.token_hex(16))
            self._path().rename(retired)
            os.fsync(root)
        shutil.rmtree(retired)
