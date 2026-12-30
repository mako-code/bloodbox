"""Publish a captured checkpoint while the VMM handles the next request."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import errno
import os
import secrets
import stat
import threading

from sdk.storage import Snapshot, _check, _storage

# Limit outstanding captures as well as flushes. Queuing unbounded guest-sized
# files would exhaust local storage if writers outrun a slow backing device.
_capacity = threading.BoundedSemaphore(4)
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bloodbox-save")


def file_template(vm, options):
    """Keep only an unlinked read-only descriptor to a complete staged image.

    Called under the session lock, possibly held by a cluster coordinator.
    No publication, durability barrier, writable descriptor or name survives.
    """
    nonce = secrets.token_hex(16)
    stage = ".saving-" + nonce
    directory = os.open(_storage(), os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        vm._checked_locked("stage", name=nonce, durable=False, incremental=True, **options)
        fd = -1
        try:
            try:
                fd = os.open(stage, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
                _check(os.fstat(fd), stat.S_ISREG)
                os.fchmod(fd, 0o400)
            finally:
                os.unlink(stage, dir_fd=directory)
            if os.fstat(fd).st_nlink:
                raise OSError("file template still has links")
            return fd
        except BaseException:
            if fd >= 0:
                os.close(fd)
            raise
    finally:
        os.close(directory)


@dataclass(frozen=True)
class PendingSnapshot:
    snapshot: Snapshot
    capture_us: int
    reflink: bool
    snapshot_method: str
    ram_written_bytes: int
    tracking: bool
    _future: object = field(repr=False)

    def done(self):
        return self._future.done()

    def result(self, timeout=None):
        """Return the published snapshot. A wait timeout leaves the save running."""
        return self._future.result(timeout=timeout)

    def __await__(self):
        # A waiter being cancelled must not cancel a queued file publication.
        import asyncio
        return asyncio.shield(asyncio.wrap_future(self._future)).__await__()


def _commit(directory, stage, destination):
    try:
        try:
            fd = os.open(stage, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
            try:
                _check(os.fstat(fd), stat.S_ISREG)
                os.fdatasync(fd)
            finally:
                os.close(fd)
            # Atomic publication without replacement, even for concurrent writers.
            os.link(stage, destination.filename, src_dir_fd=directory,
                    dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(stage, dir_fd=directory)
        os.fsync(directory)
        return destination
    finally:
        os.close(directory)
        _capacity.release()


def stage_snapshot(vm, destination, options):
    if not _capacity.acquire(blocking=False):
        raise BlockingIOError(errno.EAGAIN, "four background saves outstanding, wait for a result")
    try:
        directory = os.open(_storage(), os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            _check(os.fstat(directory), stat.S_ISDIR)
            nonce = secrets.token_hex(16)
            stage = ".saving-" + nonce
            reply = vm.checked("stage", name=nonce, durable=False, publish=destination.name, **options)
            try:
                future = _workers.submit(_commit, directory, stage, destination)
            except BaseException:
                os.unlink(stage, dir_fd=directory)
                raise
        except BaseException:
            os.close(directory)
            raise
    except BaseException:
        _capacity.release()
        raise
    return PendingSnapshot(destination, reply["elapsed_us"], reply["reflink"],
                           reply["snapshot_method"], reply["ram_written_bytes"], reply["tracking"], future)
