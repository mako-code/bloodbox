"""Private, host-side inventory of local immutable volumes and VM snapshots."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import errno
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

STATE = Path(__file__).resolve().parents[1] / "state"
NAME = r"[A-Za-z0-9_-]{1,48}"
SNAPSHOT = re.compile(
    rf"(?P<image>{NAME})\.(?P<memory>[0-9]{{2,5}})(?:\+(?P<cpus>[2-9]|[12][0-9]|3[0-2]))?(?P<docker>\+docker)?"
    rf"(?P<system>\+os)?(?:\+n(?P<side>[1-9]|[12][0-9]|3[0-5]))?"
    rf"(?:\+k-(?P<kernel>{NAME}))?(?:~(?P<volume>{NAME}))?(?P<drives>(?:~{NAME}){{0,3}})"
    rf"(?:\.(?P<workspace>{NAME}))?\.(?P<name>{NAME})\.bb"
)


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(NAME, value):
        raise ValueError("use 1-48 ASCII letters, digits, hyphens or underscores")
    return value


def _check(info, kind):
    if (not kind(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or not os.geteuid()):
        raise PermissionError("use an unprivileged user and private state directory and files")


def _storage():
    if sys.platform != "linux":
        raise NotImplementedError("the local KVM storage format requires Linux")
    _check(STATE.lstat(), stat.S_ISDIR)
    return STATE


def _sync():
    fd = os.open(_storage(), os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _raw_extents(fd, size):
    """Skip holes on filesystems that can report them, including across devices."""
    at = 0
    while at < size:
        try:
            start = os.lseek(fd, at, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                return
            if exc.errno not in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            yield at, size
            return
        if start >= size:
            return
        try:
            end = min(size, os.lseek(fd, start, os.SEEK_HOLE))
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            yield at, size
            return
        if start < at or end <= start:
            raise OSError("invalid raw disk extents")
        yield start, end
        at = end


def _clone_raw(fd, dst, size):
    try:
        # Linux FICLONE. Older Python releases lack the named constant.
        fcntl.ioctl(dst, getattr(fcntl, "FICLONE", 0x40049409), fd)
    except OSError as exc:
        if exc.errno not in (errno.ENOTTY, errno.EXDEV, errno.EINVAL, errno.EOPNOTSUPP):
            raise
        os.ftruncate(dst, 0)
        zero = bytes(1 << 20)
        for start, end in _raw_extents(fd, size):
            for pos in range(start, end, len(zero)):
                n = min(len(zero), end - pos)
                chunk = os.pread(fd, n, pos)
                if len(chunk) != n:
                    raise OSError("raw disk truncated during copy")
                if chunk != zero[:n] and os.pwrite(dst, chunk, pos) != n:
                    raise OSError("incomplete raw disk copy")
        os.ftruncate(dst, size)
    return size


def _disk_copy(source, destination, *, stored, qcow=False):
    """Atomic no-replace copy of a closed disk. Never mount guest filesystems."""
    dst = Path(destination)
    fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if stored:
            _check(before, stat.S_ISREG)
        size = before.st_size
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("use a regular disk image file")
        if (stored or not qcow) and (size % (1 << 20) or not 32 <= size >> 20 <= 131072):
            raise ValueError("use a raw disk of 32-131072 whole MiB")
        with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".copy-") as out:
            if qcow:
                from . import qcow2
                if stored:
                    expected = qcow2.pack(fd, out.fileno(), size, _raw_extents(fd, size))
                else:
                    expected = qcow2.unpack(fd, out.fileno(), size)
            else:
                expected = _clone_raw(fd, out.fileno(), size)
            after = os.fstat(fd)
            if (after.st_mtime_ns != before.st_mtime_ns or after.st_size != size or
                    os.fstat(out.fileno()).st_size != expected):
                raise OSError("disk changed during copy")
            os.fsync(out.fileno())
            os.link(out.name, dst)
    finally:
        os.close(fd)
    directory = os.open(dst.parent, os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class _Item:
    def describe(self):
        """Reported allocations include shared filesystem extents."""
        path = _storage()/self.filename
        info = path.lstat()
        _check(info, stat.S_ISREG)
        return dict(**asdict(self), bytes=info.st_size, allocated_bytes=info.st_blocks*512,
                    modified_ns=info.st_mtime_ns)

    def delete(self):
        path = _storage()/self.filename
        _check(path.lstat(), stat.S_ISREG)
        path.unlink()
        _sync()


@dataclass(frozen=True)
class Profile(_Item):
    """Local page-index hints for compatible, otherwise untrained restores."""

    image: str
    memory: int = 64
    cpus: int = 1

    def __post_init__(self):
        _name(self.image)
        if type(self.cpus) is not int or not 1 <= self.cpus <= 32:
            raise ValueError("invalid CPU count")
        minimum = 64 if self.cpus > 1 else 32
        if type(self.memory) is not int or not minimum <= self.memory <= 65536:
            raise ValueError("invalid memory size")

    @property
    def filename(self):
        return f"{self.image}.{self.memory}.{self.cpus}.bbh"

    def tune(self, warmup=":", *, timeout_ms=10000):
        """Train on a clean boot and atomically replace this performance cache."""
        from bloodbox import Box
        opts = Box._training(warmup, timeout_ms)
        if not opts:
            raise ValueError("tune requires a warmup command")
        with Box(self.image, memory=self.memory, cpus=self.cpus) as vm:
            vm.checked("exec", cmd=":")
            reply = vm.checked("tune", **opts)
        return dict(**self.describe(), hint_pages=reply["hint_pages"])


@dataclass(frozen=True)
class Volume(_Item):
    name: str

    def __post_init__(self):
        _name(self.name)

    @property
    def filename(self):
        """The name of the file in state/."""
        return f"volume.{self.name}.ext4"

    @classmethod
    def import_raw(cls, name, path):
        """Create an immutable local disk from a closed raw image file."""
        disk = cls(name)
        _disk_copy(path, _storage()/disk.filename, stored=False)
        return disk

    def export_raw(self, path):
        """Copy the raw image to a new private file, never overwriting a path."""
        _disk_copy(_storage()/self.filename, path, stored=True)
        return Path(path)

    @classmethod
    def import_qcow2(cls, name, path):
        """Import the active view of a standalone, closed QCOW2 disk."""
        disk = cls(name)
        _disk_copy(path, _storage()/disk.filename, stored=False, qcow=True)
        return disk

    def export_qcow2(self, path):
        """Write a new sparse, standalone QCOW2 v3 disk with no backing file."""
        _disk_copy(_storage()/self.filename, path, stored=True, qcow=True)
        return Path(path)

    @classmethod
    def agent_seed(cls, name, *, instance_id=None, hostname=None, network_config=None, vmgenid=None):
        """Provision the guest service in a trusted, systemd-based x86-64 cloud image.

        Optional vmgenid is a trusted matching Linux module installed inside
        this guest. Use port="agent" when booting the attached NoCloud seed.
        """
        from .nocloud import agent_data
        return cls.nocloud(name, user_data=agent_data(vmgenid), instance_id=instance_id,
                           hostname=hostname, network_config=network_config)

    @classmethod
    def nocloud(cls, name, *, user_data, instance_id=None, hostname=None,
                network_config=None, vendor_data=None):
        """Create a private cloud-init NoCloud seed. Attach as an extra drive."""
        from .nocloud import build_seed
        _name(name)
        with tempfile.TemporaryDirectory(dir=_storage(), prefix=".seed-") as directory:
            seed = build_seed(Path(directory), user_data=user_data, instance_id=instance_id,
                              hostname=hostname, network_config=network_config,
                              vendor_data=vendor_data)
            return cls.import_raw(name, seed)

    @classmethod
    def create(cls, name, size_mib=512):
        """Format a new blank file only. The host never mounts a guest filesystem."""
        disk = cls(name)
        if type(size_mib) is not int or not 32 <= size_mib <= 131072:
            raise ValueError("size_mib must be an integer from 32 to 131072")
        directory = _storage()
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".mkfs-") as f:
            os.ftruncate(f.fileno(), size_mib << 20)
            subprocess.run(["mke2fs", "-q", "-t", "ext4", "-F", "-b", "4096",
                            "-E", "root_owner=1000:1000,lazy_itable_init=1,lazy_journal_init=1",
                            "-L", "bloodbox", f.name], check=True, stdin=subprocess.DEVNULL)
            os.fsync(f.fileno())
            os.link(f.name, directory/disk.filename)
        _sync()
        return disk

    @classmethod
    def list(cls):
        """List all volumes."""
        return [cls(m[1]) for p in sorted(_storage().iterdir())
                if (m := re.fullmatch(rf"volume\.({NAME})\.ext4", p.name))]


@dataclass(frozen=True)
class Snapshot(_Item):
    image: str
    name: str
    memory: int = 64
    cpus: int = 1
    workspace: str | None = None
    volume: str | None = None
    docker: bool = False
    kernel: str | None = None
    system: bool = False
    link_side: int = 0
    drives: tuple[str, ...] = ()

    def __post_init__(self):
        _name(self.image)
        _name(self.name)
        for value in (self.workspace, self.volume, self.kernel):
            if value is not None:
                _name(value)
        if not isinstance(self.drives, tuple) or len(self.drives) > 3 or (self.drives and not self.system):
            raise ValueError("extra drives require a whole-system checkpoint")
        for disk in self.drives:
            _name(disk)
        if (type(self.memory) is not int or not 32 <= self.memory <= 65536
                or type(self.cpus) is not int or not 1 <= self.cpus <= 32
                or type(self.docker) is not bool or (self.kernel and (self.docker or self.memory < 256))
                or type(self.link_side) is not int or not 0 <= self.link_side <= 35
                or (self.link_side and (self.docker or self.memory < 64))
                or (self.link_side == 35 and self.system)
                or type(self.system) is not bool or (self.system and
                   (self.image != "system" or self.docker or self.workspace or not self.volume or self.memory < 64))):
            raise ValueError("invalid snapshot configuration")
        if len(self.filename) > 255:
            raise ValueError("combined snapshot filename exceeds 255 bytes")

    @property
    def filename(self):
        """The name of the file in state/, which also encodes the configuration."""
        profile = f"+{self.cpus}" if self.cpus != 1 else ""
        if self.docker:
            profile += "+docker"
        if self.system:
            profile += "+os"
        if self.link_side:
            profile += f"+n{self.link_side}"
        if self.kernel:
            profile += "+k-" + self.kernel
        if self.volume:
            profile += "~" + self.volume
        for disk in self.drives:
            profile += "~" + disk
        if self.workspace:
            profile += "." + self.workspace
        return f"{self.image}.{self.memory}{profile}.{self.name}.bb"

    @classmethod
    def list(cls, image=None):
        """List saved VMs, optionally of one image."""
        items = []
        for p in sorted(_storage().iterdir()):
            m = SNAPSHOT.fullmatch(p.name)
            if not m or (image is not None and m["image"] != image):
                continue
            try:
                item = cls(m["image"], m["name"], int(m["memory"]), int(m["cpus"] or 1),
                           m["workspace"], m["volume"], bool(m["docker"]), m["kernel"], bool(m["system"]),
                           int(m["side"] or 0), tuple(m["drives"].split("~")[1:]))
            except ValueError:
                continue
            if item.filename == p.name:
                items.append(item)
        return items

    def branch(self, *, link=None, disk_mode="auto", clock=None, allow_hosts=None, limits=None):
        """Restore independently. Use disk_mode='memory' for a private RAM overlay on each disk.

        A checkpoint never stores network permission. Pass allow_hosts again
        for a VM saved with it, or the restored guest stays offline.
        """
        from bloodbox import Box, Endpoint, System
        if link is not None and (not self.link_side or not isinstance(link, Endpoint)
                                 or link.side != self.link_side):
            raise ValueError("use a new endpoint matching the captured side")
        opts = asdict(self)
        opts["snapshot"] = opts.pop("name")
        opts["_link_side"] = opts.pop("link_side")
        opts["limits"] = limits
        if allow_hosts is not None:
            if self.link_side != 35:
                raise ValueError("allow_hosts requires a checkpoint of a VM created with it")
            opts["allow_hosts"] = allow_hosts
        opts.pop("drives")
        opts["link"] = link
        opts["disk_mode"] = disk_mode
        opts["clock"] = clock
        if opts.pop("system"):
            box = System(self.volume, drives=self.drives, memory=self.memory, cpus=self.cpus, kernel=self.kernel,
                         snapshot=self.name, _link_side=self.link_side, link=link, disk_mode=disk_mode, clock=clock,
                         limits=limits)
        else:
            box = Box(**opts)
        try:
            box.checked("info")
            return box
        except BaseException:
            box.close()
            raise
