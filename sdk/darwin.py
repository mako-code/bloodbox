"""Private Apple silicon templates from the native checkpoint broker."""
from contextlib import ExitStack
import fcntl
import os
import socket
import stat
import threading

from bloodbox import Box, Template


SPARE_SECONDS = 30


def _copy(fd):
    # Even a caller with a closed standard stream needs descriptors >= 3.
    return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)


def give(channel, seed):
    """Send the files of a template, or of the one that seed() makes, to a starting controller.

    Returns whether that is still there.
    """
    with ExitStack() as held:
        if callable(seed):
            seed = [file.fileno() for file in held.enter_context(seed())._parts]
        try:
            socket.send_fds(channel, [b"T"], seed)
        except OSError:
            return False
        return True


class Spare:
    """The process for the next fork of a VM, waiting for its template.

    Starting a process takes most of a fork, above all on a Mac that was idle.
    It has no guest yet, and ends after a while without a fork.
    """

    def __init__(self):
        self._held = []  # at most one, and whoever pops it owns it

    def start(self, vm):
        if self._held:
            return
        home = os.environ.get("BLOODBOX_HOME")
        try:
            box = Box(vm.image, checkpoints=True, docker=vm.docker, _mac_seed=())
        except OSError:
            return  # the next fork starts its own, or tells why not
        # The timer must not keep a forgotten VM alive.
        timer = threading.Timer(SPARE_SECONDS, self.close)
        timer.daemon = True
        self._held.append((box, timer, home))
        try:
            timer.start()
        except RuntimeError:  # no more threads
            self.close()

    def take(self):
        try:
            box, timer, home = self._held.pop()
        except IndexError:
            return None
        timer.cancel()
        if not box.closed and home == os.environ.get("BLOODBOX_HOME"):
            return box
        box._kill()
        return None

    def close(self):
        box = self.take()
        if box is not None:
            box._kill()  # it has no state to lose


class AppleTemplate(Template):
    """Own only read-only files. Branches borrow duplicates until startup."""

    def __init__(self, image, memory, cpus, borrowed, docker=False):
        with ExitStack() as hold:
            state = _copy(borrowed[0])
            try:
                super().__init__(image, memory, state, cpus=cpus, docker=docker, storage="file", prefetch=False)
            except BaseException:
                os.close(state)
                raise
            hold.callback(self._file.close)
            self._parts = [self._file]
            for part in borrowed[1:]:
                fd = _copy(part)
                try:
                    file = os.fdopen(fd, "rb", buffering=0)
                except BaseException:
                    os.close(fd)
                    raise
                hold.callback(file.close)
                self._parts.append(file)
            hold.pop_all()

    def _duplicate(self, *, hints=True):
        if not hints:
            raise NotImplementedError("trained templates require Linux")
        with self._lock:
            return AppleTemplate(self.image, self.memory, self.cpus, [f.fileno() for f in self._parts],
                                 self.docker)

    def _branch(self, copy_disk=False, link=None, trace=None, reuse=False):
        if copy_disk is not False or link is not None or trace is not None:
            raise ValueError("Apple silicon branches use a private copy-on-write disk and no link")
        with ExitStack() as held:
            parts = []
            with self._lock:
                for file in self._parts:
                    fd = _copy(file.fileno())
                    held.callback(os.close, fd)
                    parts.append(fd)
            engine = {"docker": True} if self.docker else {}
            return Box(self.image, checkpoints=True, _mac_seed=parts, **engine)

    def close(self):
        with self._lock:
            for file in self._parts:
                file.close()


def capture(vm):
    """Requires the VM lock. The datagram must already exist before the OK reply."""
    if vm._probing:
        raise ValueError("template cannot publish state during a pool probe")
    channel = vm._mac_templates
    if channel is None:
        raise NotImplementedError("private templates require checkpoints=True")
    info = vm._checked_locked("info")
    if info.get("templates") is not True:
        raise NotImplementedError("this controller does not support private templates")
    reply = vm._checked_locked("template")
    try:
        # Keep each descriptor non-inheritable. Use pass_fds only for the
        # precise files needed by a startup, including concurrent branches.
        with ExitStack() as held:
            tag, parts, flags, _ = socket.recv_fds(channel, 1, 7)
            for fd in parts:
                held.callback(os.close, fd)
            if (tag != b"T" or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                    or not 3 <= len(parts) <= 7 or type(reply.get("fd_count")) is not int
                    or len(parts) != reply["fd_count"]):
                raise RuntimeError("invalid native template descriptor response")
            for fd in parts:
                os.set_inheritable(fd, False)
                if (not stat.S_ISREG(os.fstat(fd).st_mode)
                        or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
                    raise RuntimeError("expected read-only template files")
            return AppleTemplate(vm.image, info["mem_mib"], info["cpus"], parts,
                                 info.get("docker") is True)
    except BaseException:
        # Never associate a stale datagram with a later checkpoint.
        channel.close()
        vm._mac_templates = None
        raise
