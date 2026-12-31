"""Small synchronous client for the local bloodbox JSON Lines protocol."""
import base64
from collections.abc import Mapping
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
import threading
import time

from sdk import seals
from sdk.asynchronous import AsyncBox, AsyncSystem, AsyncTemplate
from sdk.serial import Console, Halt, Serial
from sdk.pools import Pool, AsyncPool
from sdk.streams import AsyncConnection, Connection, StreamTimeout, Transfer
from sdk.processes import AsyncProcess, Process, ProcessChunk, ProcessLimit, ProcessPaused, ProcessTimeout
from sdk.lsp import AsyncLanguageServer, LanguageServer, LanguageServerError, ProtocolError, uri as workspace_uri
from sdk.link import Endpoint, Link, Runner
from sdk.cluster import Cluster, ClusterTemplate

__version__ = "0.1.10"
ROOT = Path(__file__).resolve().parent
DARWIN = sys.platform == "darwin"
_CELLS = ("shell", "python", "javascript")
_TERMINAL = ("term_open", "term_io", "term_close")
_LOOPBACK = ("wait_port", "tcp", "connect", "stream", "disconnect", "connections")
_JOBS = ("jobs", "job_start", "job_poll", "job_pause", "job_resume", "job_stop", "advance")
_SAVEPOINTS = ("savepoint", "rollback", "release")
if sys.platform == "linux":
    from sdk.storage import Profile, Snapshot, Volume
    from sdk.cluster_store import ClusterSnapshot


class ToolError(RuntimeError):
    """A completed, unsuccessful tool call. All the output is on result."""

    def __init__(self, op, result):
        self.op = op
        self.result = result
        detail = result.get("error") or result.get("stderr") or f"exit {result.get('code', 1)}"
        super().__init__(f"{op}: {detail.strip()}")


class Attempt:
    """Request that a clean exit from an attempt or a savepoint keep the changes."""

    def __init__(self):
        self._commit = False

    def commit(self):
        """Keep the changes if the block ends without an exception."""
        self._commit = True


def _launch():
    """The bloodbox command of an installed checkout."""
    launcher = ROOT / "bloodbox"
    if not (ROOT / ("macos/build" if DARWIN else "build")).is_dir() or not launcher.is_file():
        sys.exit("bloodbox: install from a prepared checkout with pip install -e, after make")
    os.execv(launcher, [str(launcher), *sys.argv[1:]])


def _seals():
    return seals.ALL


def _memfd(purpose):
    flags = os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING | getattr(os, "MFD_NOEXEC_SEAL", 0)
    fd = os.memfd_create(f"bloodbox-{purpose}", flags)
    try:
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


_WRONG_BOOT_STATE = 3  # see host/machine.blood


def _wait_controller(process, timeout_ms):
    """Wait for exit without rounding short KVM teardowns up to a polling interval."""
    if process.poll() is not None:
        return
    if hasattr(os, "pidfd_open"):
        try:
            fd = os.pidfd_open(process.pid)
        except OSError:
            # The child may have been reaped concurrently. Older kernels
            # and controllers at their descriptor limit also land here.
            pass
        else:
            try:
                exited = select.poll()
                exited.register(fd, select.POLLIN)
                exited.poll(timeout_ms)
                # Check once more on a timeout to cover an exit at the deadline.
                process.wait(timeout=0)
                return
            finally:
                os.close(fd)
    process.wait(timeout=timeout_ms / 1000)


def _mac_options(image, memory, snapshot, workspace, cpus, disk, checkpoints, seed=None, docker=False):
    if workspace is not None:
        raise NotImplementedError("project disks require the Linux backend")
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,47}", image):
        raise ValueError("invalid image name")
    command = [str(ROOT / "macos/build/bloodbox"), "serve"]
    if docker:
        command.append("--docker")
    if checkpoints:
        if disk is not None:
            raise ValueError("macOS checkpoints require a disposable root disk")
        command.append("--checkpoints")
    if seed is not None:
        if snapshot is not None or not checkpoints or memory is not None or cpus != 1:
            raise ValueError("a private template fixes the machine configuration")
        command.extend(["--from-template", "-"])
    elif snapshot is not None:
        if disk is not None or memory is not None or cpus != 1:
            raise ValueError("a macOS snapshot fixes the memory, disk and CPU count")
        if snapshot is True:
            command.append("--snapshot")
        elif isinstance(snapshot, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", snapshot):
            command.extend(["--from", snapshot])
        else:
            raise ValueError("use a snapshot name or True for the image's prepared snapshot")
    else:
        command.extend(["--mem", str((1024 if docker else 256) if memory is None else memory), "--cpus", str(cpus)])
        if disk is not None:
            command.extend(["--disk", str(Path(disk).absolute())])
    return [*command, image]


def _uses_cells(op, args):
    if op in _CELLS or op == "cell_close":
        return True
    if op == "trial":
        return args.get("language") in _CELLS
    steps = args.get("steps")
    return (op == "run_steps" and isinstance(steps, (list, tuple))
            and any(isinstance(s, dict) and (s.get("op") in _CELLS or s.get("op") == "cell_close")
                    for s in steps))


def _mac_request(op, args):
    if op in ("pause", "resume"):
        raise NotImplementedError(f"{op} requires the Linux backend")
    if args.get("remember"):
        raise NotImplementedError("remember requires the Linux backend")
    if op in ("read", "write") and args.pop("base64", False):
        args["encoding"] = "base64"
    if op == "edit" and "data" in args:
        args["new"] = args.pop("data")
    if op in ("exec", "trial", "tcp") or op in _CELLS:
        args.setdefault("timeout_ms", 10000)
        args.setdefault("limit", 16384)
    if op in ("term_open", "term_io", "stream"):
        args.setdefault("wait_ms", 25)
        args.setdefault("limit", 16384)


def _mac_result(op, result):
    # The native CLI distinguishes transport success from command success.
    result.setdefault("code", 0 if result["ok"] else 1)
    if op in ("exec", "trial") or op in _CELLS or op in _TERMINAL or op in _LOOPBACK:
        result["ok"] = result["ok"] and result["code"] == 0
        if op in _LOOPBACK:
            result.setdefault("timed_out", False)
    elif op in ("job_poll", "job_stop"):
        # A requested stop normally terminates the job by SIGKILL.
        result["ok"] = result["ok"] and (result["code"] == 0 or
                                           (op == "job_stop" and result["code"] == 137))
    elif op == "read" and result["ok"]:
        result["stdout"] = result.pop("content")
        result["stdout_truncated"] = result.pop("truncated")
    elif op == "info" and result["ok"]:
        result["stdout"] = json.dumps(result, separators=(",", ":"))
    result.setdefault("stdout", "")
    result.setdefault("stderr", "")
    return result


class Box:
    """One persistent microVM. Use separate Box instances for parallel work."""

    def __init__(self, image="alpine", *, memory=None, snapshot=None, workspace=None,
                 cpus=1, disk=None, docker=False, volume=None, transport="auto",
                 checkpoints=None, prefetch=True, page_policy="auto", kernel=None, sparse_ram=None, link=None,
                 observe=True, disk_mode="auto", clock=None, page_reporting=None, burst_us=0,
                 seedable=False, ram_readahead=None, restore="auto", boot="auto", mitigations="auto",
                 allow_hosts=None, limits=None, remember=False, _link_side=0, _seed=None, _system=False, _boot_args="", _console="ttyS0", _port=None,
                 _copy_disk=False, _drives=(), _trace=None, _plan=None,
                 _cluster=False, _mac_seed=None):
        self.image = image
        from sdk.limits import check
        self.limits = check(limits)
        if link is not None and (not isinstance(link, Endpoint) or _link_side not in (0, link.side)):
            raise ValueError("supply the matching endpoint of a private Link")
        self.link_side = link.side if link is not None else _link_side
        self.allow_hosts = None
        self._log_fd = None
        if allow_hosts is not None:
            from sdk.egress import Rules, SIDE
            if (sys.platform != "linux" or link is not None or _system or docker
                    or _link_side not in (0, SIDE)):
                raise ValueError("allow_hosts requires an ordinary Linux agent without a private link")
            if isinstance(allow_hosts, str) or not allow_hosts:
                raise ValueError("allow_hosts requires a non-empty list of host names")
            self.allow_hosts = tuple(allow_hosts)
            Rules(self.allow_hosts)
            self.link_side = SIDE
        if type(seedable) is not bool:
            raise ValueError("seedable must be a boolean")
        if seedable and (sys.platform != "linux" or self.link_side or _system or _seed is not None
                         or snapshot is not None or volume is not None or sparse_ram
                         or page_policy == "huge"):
            raise ValueError("seedable requires a fresh Linux agent VM without links, volumes, "
                             "sparse slots or forced huge pages")
        self._seed_ram_fd = None
        if (type(self.link_side) is not int or not 0 <= self.link_side <= 35
                or (self.link_side and (sys.platform != "linux" or docker
                    or (memory is not None and (type(memory) is not int or memory < 64))))):
            raise ValueError("private links use ordinary Linux guests with at least 64 MiB")
        self._runner = None
        self.system = _system
        self.boot_args = _boot_args
        if _console not in ("ttyS0", "hvc0") or (not _system and _console != "ttyS0"):
            raise ValueError("use ttyS0 or hvc0 for a whole-system console")
        if _port not in (None, "raw", "agent") or (_port and not _system):
            raise ValueError("use raw, agent or None for a whole-system serial port")
        if _system and (sys.platform != "linux" or image != "system" or docker or workspace
                       or volume is None or not isinstance(_boot_args, str) or "\0" in _boot_args
                       or len(_boot_args.encode()) > 768):
            raise ValueError("system guests require a Linux root volume and at most 768 boot argument bytes")
        if not isinstance(docker, bool) or (docker and image != "docker") or (DARWIN and image == "docker" and not docker):
            raise ValueError("pair the docker image with docker=True to run an engine")
        self.docker = docker
        if kernel is not None and (DARWIN or docker or not isinstance(kernel, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", kernel)
                or (memory is not None and (type(memory) is not int or memory < 256))):
            raise ValueError("use a named Linux kernel with at least 256 MiB and no Docker engine")
        self.kernel = kernel
        if page_reporting is not None and (type(page_reporting) is not bool or DARWIN
                                            or not (kernel or _system)):
            raise ValueError("page_reporting requires a boolean and a Linux Virtio balloon")
        if sparse_ram is not None and (DARWIN or type(sparse_ram) is not bool):
            raise ValueError("sparse_ram is an optional Linux-only boolean")
        self.sparse_ram = sparse_ram
        default = 1024 if docker else 512 if kernel else 256 if DARWIN else 64
        self.memory = default if memory is None else memory
        self.workspace = workspace
        if volume is not None:
            if DARWIN:
                raise NotImplementedError("on macOS use disk= for a persistent root disk")
            volume = volume.name if isinstance(volume, Volume) else Volume(volume).name
        self.volume = volume
        if disk_mode not in ("auto", "file", "memory") or (disk_mode != "auto" and volume is None):
            raise ValueError("use disk_mode='auto', or 'memory'/'file' with a Linux volume")
        self.disk_mode = "file" if _copy_disk else disk_mode
        if clock is not None and (DARWIN or clock not in ("active", "wall")):
            raise ValueError("use clock='active' or 'wall' on Linux")
        self.clock = None if DARWIN else (clock or "active")
        if not isinstance(_drives, (tuple, list)) or len(_drives) > 3 or (_drives and not _system):
            raise ValueError("use a list of up to three extra system drives")
        self.drives = tuple(d.name if isinstance(d, Volume) else Volume(d).name for d in _drives)
        self.cpus = cpus
        if checkpoints is not None and type(checkpoints) is not bool:
            raise ValueError("checkpoints must be a boolean")
        if not DARWIN and checkpoints is False:
            raise ValueError("checkpoint support is built into the Linux backend")
        self.checkpoints = not DARWIN if checkpoints is None else checkpoints
        if type(prefetch) is not bool or (DARWIN and not prefetch):
            raise ValueError("the prefetch toggle applies to Linux KVM only")
        self.prefetch = prefetch
        if type(ram_readahead) not in (bool, type(None)) or (ram_readahead and (
                sys.platform != "linux" or _system or not prefetch or page_policy == "huge")):
            raise ValueError("RAM read-ahead requires a Linux agent with prefetch and auto or small pages")
        self.ram_readahead = ram_readahead
        if type(observe) is not bool or (DARWIN and not observe):
            raise ValueError("the page observation toggle applies to Linux KVM only")
        self.observe = observe
        if page_policy not in ("auto", "huge", "small") or (DARWIN and page_policy != "auto"):
            raise ValueError("use auto, or huge/small on Linux KVM")
        self.page_policy = page_policy
        if restore not in ("auto", "copy", "shared") or (DARWIN and restore != "auto"):
            raise ValueError("use auto, or copy/shared on Linux KVM")
        self.restore_policy = restore
        if boot not in ("auto", "lean", "cold") or (DARWIN and boot != "auto"):
            raise ValueError("use auto, or lean/cold on Linux KVM")
        if mitigations not in ("auto", "off") or (mitigations == "off" and (
                DARWIN or kernel or _system or snapshot is not None)):
            raise ValueError("mitigations takes auto, or off for a new Linux VM with the compact kernel")
        if type(remember) not in (bool, int) or not 0 <= remember <= 1 << 20:
            raise ValueError("remember takes a boolean or a limit in MiB")
        if remember and (DARWIN or snapshot is not None or _seed is not None or seedable or _system or docker
                         or volume is not None or link is not None):
            raise ValueError("remember requires a new Linux agent VM without a snapshot, disk or link")
        self.remember = remember
        # A fork has no such options and so starts from the default boot state.
        self._default_boot = boot == mitigations == "auto"
        self._lock = threading.RLock()
        self._attempt_active = False
        self._managed_points = []
        self._savepoints_checked = not DARWIN
        self._cluster_mark = False
        self._probing = False
        self._capture_checked = not DARWIN
        self._trial_checked = not DARWIN
        self._steps_checked = not DARWIN
        self._cells_checked = not DARWIN
        self._pty_checked = not DARWIN
        self._loopback_checked = not DARWIN
        self._jobs_checked = not DARWIN
        self._forks_checked = False
        self._spare = None
        self._channel = self._mac_templates = remote = None
        if transport == "auto":
            shared = (sys.platform == "linux" and len(os.sched_getaffinity(0)) > 1
                      and (ROOT / "build/libbbchannel.so").is_file())
            transport = "shared" if shared else "pipe"
        if transport not in ("pipe", "shared") or (DARWIN and transport != "pipe"):
            raise ValueError("use auto, pipe, or shared on Linux")
        self.transport = transport
        if (type(burst_us) is not int or not 0 <= burst_us <= 128 or
                (burst_us and (transport != "shared" or cpus != 1 or kernel or docker
                               or self.link_side or volume or self.system))):
            raise ValueError("burst_us requires 0 or 1–128 on a one-vCPU Linux shared agent without a link or disk")
        self.burst_us = burst_us
        self._rpc = rpc_fd = link_fd = outer = self._proxy = None
        env = {}
        descriptors = []
        if _mac_seed is not None and not DARWIN:
            raise ValueError("a native Mac template requires macOS")
        if DARWIN:
            command = _mac_options(image, memory, snapshot, workspace, cpus, disk, self.checkpoints, _mac_seed,
                                   docker)
            if self.checkpoints:
                self._mac_templates, remote = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                self._mac_templates.setblocking(False)
                remote.set_inheritable(True)
                env["BLOODBOX_TEMPLATE_CHAN_FD"] = str(remote.fileno())
            if "BLOODBOX_HOME" in os.environ:
                env["BLOODBOX_HOME"] = str(ROOT / os.environ["BLOODBOX_HOME"])
        elif sys.platform == "linux":
            if disk is not None:
                raise NotImplementedError("persistent root disks require macOS")
            command = ["build/bloodbox", "serve", image]
            if _cluster:
                if link is None or snapshot is None or _seed is not None:
                    raise ValueError("a cluster restore requires its network and checkpoint")
                env["BLOODBOX_BOOT_CLUSTER"] = "1"
            if snapshot is not None:
                if not isinstance(snapshot, str) or not snapshot:
                    raise ValueError("a named snapshot is required on Linux")
                command.append(snapshot)
            env["BLOODBOX_MEMORY_MIB"] = str(self.memory)
            env["BLOODBOX_CPUS"] = str(cpus)
            env["BLOODBOX_CLOCK"] = self.clock
            if self.burst_us:
                env["BLOODBOX_BURST_US"] = str(self.burst_us)
            if sparse_ram is not None:
                env["BLOODBOX_SPARSE_RAM"] = "1" if sparse_ram else "0"
            if page_reporting is not None:
                env["BLOODBOX_PAGE_REPORTING"] = "1" if page_reporting else "0"
            if not prefetch:
                env["BLOODBOX_PREFETCH"] = "0"
            # Under a tight memory limit, memory prepared for nothing could stop the VM.
            tight = ram_readahead is None and (self.limits or {}).get("memory", self.memory) < self.memory
            if ram_readahead is False or tight:
                env["BLOODBOX_RAM_READAHEAD"] = "0"
            if not observe:
                env["BLOODBOX_OBSERVE"] = "0"
            if page_policy != "auto":
                env["BLOODBOX_PAGE_MODE"] = page_policy
            if boot != "auto":
                env["BLOODBOX_BOOT"] = boot
            if mitigations != "auto":
                env["BLOODBOX_MITIGATIONS"] = mitigations
            if restore != "auto":
                env["BLOODBOX_RESTORE"] = restore
            if remember:
                # Everything else that shapes the VM is known to the controller.
                env["BLOODBOX_REMEMBER"] = json.dumps([sorted(self.allow_hosts or ()), self.clock], separators=(",", ":"))
                if remember is not True:
                    env["BLOODBOX_REMEMBER_MIB"] = str(remember)
            if self.disk_mode != "auto":
                env["BLOODBOX_DISK_MODE"] = self.disk_mode
            if self.system:
                env["BLOODBOX_SYSTEM"] = "1"
                env["BLOODBOX_BOOT_ARGS"] = self.boot_args
                env["BLOODBOX_BOOT_CONSOLE"] = _console
                if _port:
                    env["BLOODBOX_SYSTEM_PORT"] = _port
                env["BLOODBOX_DRIVES"] = ",".join(self.drives)
            if docker:
                env["BLOODBOX_DOCKER"] = "1"
            if kernel:
                env["BLOODBOX_KERNEL"] = kernel
            if volume:
                env["BLOODBOX_VOLUME"] = volume
            if workspace is not None:
                if not isinstance(workspace, str) or not workspace:
                    raise ValueError("workspace must be a packed project name")
                env["BLOODBOX_WORKSPACE"] = workspace
            self._channel, remote = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            descriptors.append(remote.fileno())
            env["BLOODBOX_TEMPLATE_CHANNEL"] = str(remote.fileno())
        else:
            raise NotImplementedError("bloodbox requires Linux/KVM or Apple Silicon macOS")
        if _seed is not None:
            seed_fd, storage = _seed
            descriptors.append(seed_fd)
            key = "BLOODBOX_TEMPLATE_FILE_FD" if storage == "file" else "BLOODBOX_TEMPLATE_FD"
            env[key] = str(seed_fd)
            if storage == "pending":
                env["BLOODBOX_TEMPLATE_WAIT"] = "1"
            if _trace is not None:
                env["BLOODBOX_TRACE"] = "precise" if _trace else "coarse"
            if _plan is not None:
                descriptors.append(_plan)
                env["BLOODBOX_PLAN_FD"] = str(_plan)
        try:
            if seedable:
                self._seed_ram_fd = _memfd("seed-ram")
                descriptors.append(self._seed_ram_fd)
                env["BLOODBOX_SEED_RAM_FD"] = str(self._seed_ram_fd)
            if self.link_side:
                env["BLOODBOX_LINK_SIDE"] = str(self.link_side)
            if link is not None:
                link_fd = link._take()
                descriptors.append(link_fd)
                env["BLOODBOX_LINK_FD"] = str(link_fd)
            if transport == "shared":
                from sdk.channel import Channel
                rpc_fd = _memfd("rpc")
                self._rpc = Channel(rpc_fd)
                descriptors.append(rpc_fd)
                env["BLOODBOX_SHM_FD"] = str(rpc_fd)
            if self.allow_hosts is not None:
                from sdk import egress
                self._log_fd = _memfd("network-log")
                inner, outer = egress._pair()
                link_fd = inner.detach()
                descriptors.append(link_fd)
                env["BLOODBOX_LINK_FD"] = str(link_fd)
            if self.limits:
                from sdk.limits import environment, wrap
                command = wrap(self.limits, command)
                env.update(environment(self.limits))
            # On macOS only a call without cwd and pass_fds avoids a fork of this
            # process. The controller closes whatever else it inherits.
            inherit = dict(close_fds=False) if DARWIN else dict(cwd=ROOT, pass_fds=descriptors)
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, **inherit,
            )
            if outer is not None:
                try:
                    self._proxy = egress.attach(self.allow_hosts, self._log_fd, outer.fileno(), self.process.pid)
                except BaseException:
                    self.process.kill()
                    self.process.communicate()
                    raise
        except BaseException:
            self._drop_seed_ram()
            self._drop_log()
            if self._rpc is not None:
                self._rpc.close()
            if self._channel is not None:
                self._channel.close()
            if self._mac_templates is not None:
                self._mac_templates.close()
            raise
        finally:
            if link_fd is not None:
                os.close(link_fd)
            if outer is not None:
                outer.close()
            if rpc_fd is not None:
                os.close(rpc_fd)
            if remote is not None:
                remote.close()
        # With an empty seed the process waits for _restored().
        if DARWIN and (snapshot is not None or _mac_seed):
            self._restored(_mac_seed)

    def _restored(self, seed, meanwhile=None):
        try:
            if seed is not None:
                from sdk.darwin import give
                if not give(self._mac_templates, seed):
                    self.process.stdin.close()
                    raise RuntimeError(f"bloodbox disconnected (status {self.process.wait()})")
            if meanwhile is not None:
                meanwhile()
            config = self.info()
            self.cpus, self.memory = config["cpus"], config["mem_mib"]
            self._forks_checked = config.get("templates") is True
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _line(op, args):
        if DARWIN:
            _mac_request(op, args)
        return (json.dumps(dict(op=op, **args), ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")) + "\n").encode()

    def _read_reply(self, op):
        response = self.process.stdout.readline()
        if not response:
            raise RuntimeError(f"bloodbox disconnected (status {self.process.wait()})")
        result = json.loads(response)
        return _mac_result(op, result) if DARWIN else result

    def call(self, op, **args):
        """Return a structured result. Guest errors are values, transport errors raise."""
        with self._lock:
            if op == "seal_template":
                raise ValueError("use seal_template() to obtain the template descriptor")
            if DARWIN and op == "template":
                raise ValueError("use template() for the descriptor exchange")
            if op in _SAVEPOINTS:
                if self._cluster_mark or self._probing:
                    raise ValueError("savepoints require an independent session")
                if op != "savepoint" and args.get("ticket") in self._managed_points:
                    raise ValueError("the savepoint context owns this ticket")
                if not self._has_savepoints():
                    raise NotImplementedError("savepoints require an updated native controller")
            if self._probing and op in {
                "save_volume", "snapshot", "stage", "delete", "template", "trace_finish", "tune",
            }:
                raise ValueError(f"{op} cannot publish state during a pool probe")
            if (self._attempt_active or self._cluster_mark) and (op == "trial" and args.get("to_mark") or op in {
                "mark", "rewind", "unmark", "boot", "power_cycle", "stop", "restore", "park", "pause", "resume",
            }):
                owner = "cluster mark" if self._cluster_mark else "active attempt's rollback point"
                raise ValueError(f"{op} cannot change the {owner}")
            if op == "trial" and not self._trial_checked:
                # Older Mac binaries reply 'unknown op' with code 1. Never
                # expose that as a command which ran and failed its test.
                if self._exchange("info", {}).get("trial") is not True:
                    raise NotImplementedError("trials require native trial support and checkpoints=True")
                self._trial_checked = True
            if not self._capture_checked and op in ("exec", "trial") and args.get("capture", "head") != "head":
                self._check_capture()
            if op == "run_steps":
                self._check_steps()
            if not self._cells_checked and _uses_cells(op, args):
                self._check_cells()
            if not self._pty_checked and op in _TERMINAL:
                if not isinstance(self._exchange("info", {}).get("pty"), bool):
                    raise NotImplementedError("terminals require an updated native controller")
                self._pty_checked = True
            if not self._loopback_checked and op in _LOOPBACK:
                self._check_loopback()
            if not self._jobs_checked and op in _JOBS:
                if self._exchange("info", {}).get("background_jobs") is not True:
                    raise NotImplementedError("the native guest does not support background jobs")
                self._jobs_checked = True
            reply = self._exchange(op, args)
            if self._seed_ram_fd is not None and op in ("boot", "stop", "restore", "park") and reply["ok"]:
                self._drop_seed_ram()
            return reply

    def _has_savepoints(self):
        if not self._savepoints_checked:
            self._savepoints_checked = type(self._exchange("info", {}).get("savepoint_depth")) is int
        return self._savepoints_checked

    def _check_loopback(self):
        if not isinstance(self._exchange("info", {}).get("loopback"), bool):
            raise NotImplementedError("loopback requires an updated native controller")
        self._loopback_checked = True

    def _check_cells(self):
        # Reject older controllers before sending even the first batch frame.
        # The controller checks the active guest again after every restore.
        if not isinstance(self._exchange("info", {}).get("resident_cells"), bool):
            raise NotImplementedError("interpreter cells require an updated native controller")
        self._cells_checked = True

    def _check_steps(self):
        # Older Mac binaries refuse the request with code 1, like a failed step.
        # New ones check the currently loaded guest on every request.
        if not self._steps_checked:
            if not isinstance(self._exchange("info", {}).get("run_steps"), bool):
                raise NotImplementedError("run_steps requires an updated native controller")
            self._steps_checked = True

    def _check_capture(self):
        # Older Mac controllers ignored the option. New ones also check
        # the currently loaded guest on every request, including restores.
        if not self._capture_checked:
            if not isinstance(self._exchange("info", {}).get("exec_capture"), list):
                raise NotImplementedError("exec capture requires an updated native controller")
            self._capture_checked = True

    def _exchange(self, op, args):
        if self._rpc is not None and self._rpc.compact_enabled:
            short = self._rpc.text(self.process, op, args)
            if short is not None:
                return short
        line = self._line(op, args)
        if self._rpc is not None:
            return self._rpc.call(self.process, op, line)
        self.process.stdin.write(line)
        self.process.stdin.flush()
        return self._read_reply(op)

    def _checked_locked(self, op, **args):
        """Internal RPC under a session lock held by this caller or its group coordinator."""
        reply = self._exchange(op, args)
        if not reply["ok"]:
            raise ToolError(op, reply)
        return reply

    def _bytes_call(self, op, data=b"", **args):
        """Return bytes on both control transports. Only specific tool calls accept binary frames."""
        if DARWIN and op not in ("exec", "process_io", "tcp", "stream"):
            raise NotImplementedError("binary streams require Linux")
        if not isinstance(data, bytes):
            raise TypeError("expected bytes")
        if len(data) > 262144:
            return dict(ok=False, code=1, error="input exceeds 262144 bytes", stdout=b"", stderr=b"")
        if self._rpc is not None and self._rpc.binary_enabled:
            header = self._line(op, args)[:-1]
            with self._lock:
                return self._rpc.binary(self.process, op, header, data)
        if op == "write":
            args["data"] = base64.b64encode(data).decode("ascii")
        elif data:
            args["stdin"] = base64.b64encode(data).decode("ascii")
            args["stdin_base64"] = True
        result = self.call(op, base64=True, **args)
        for key in ("stdout", "stderr"):
            result[key] = base64.b64decode(result[key], validate=True)
        return result

    def _file_bytes(self, op, data=b"", **args):
        result = self._bytes_call(op, data, **args)
        result["stderr"] = result["stderr"].decode("utf-8", "replace")
        if not result["ok"]:
            raise ToolError(op, result)
        return result

    def batch(self, requests, *, atomic=False):
        """Pipeline workspace calls in order. With atomic=True undo all on any error.

        All calls are attempted. Externally observed output cannot be rolled back.
        For errors that stop the VM, recovery requires an earlier checkpoint.
        """
        allowed = {"exec", "exec_many", "run_steps", "read", "read_many", "write", "edit", "info", "ping",
                   *_CELLS, "cell_close", "connections", "stream"}
        if not DARWIN:
            allowed.update(("find", "search", "changes", "original", "readlink", "original_link",
                            "apply", "patch",
                            "processes", "process_io"))
        # Send a group that fits in one empty pipe, then drain every reply.
        # A larger individual line is safe on its own. Sending an arbitrary
        # number of lines before reading can deadlock on two full pipes.
        # The shared channel copies a whole group before dispatch, then
        # streams bounded reply arrays as necessary. One byte is the tag.
        maximum = ((1 << 20) - 1 if self._rpc is not None else
                   os.fpathconf(self.process.stdin.fileno(), "PC_PIPE_BUF"))
        groups, current, size = [], [], 0
        check_capture = check_steps = check_cells = check_loopback = False
        for request in requests:
            args = dict(request)
            op = args.pop("op", None)
            if op not in allowed:
                raise ValueError(f"invalid batch operation: {op}")
            if DARWIN and op == "exec" and args.get("capture", "head") != "head":
                check_capture = True
            check_steps |= op == "run_steps"
            if DARWIN and _uses_cells(op, args):
                check_cells = True
            if DARWIN and op in _LOOPBACK:
                check_loopback = True
            line = self._line(op, args)
            if current and (size + len(line) > maximum or len(current) == 128):
                groups.append(current)
                current, size = [], 0
            current.append((op, line))
            size += len(line)
        if not current:
            return []
        groups.append(current)
        replies = []
        with self._lock:
            if check_capture:
                self._check_capture()
            if check_steps:
                self._check_steps()
            if check_cells and not self._cells_checked:
                self._check_cells()
            if check_loopback and not self._loopback_checked:
                self._check_loopback()
            layered = atomic and self._has_savepoints()
            if layered:
                point = self.create_savepoint()
            elif atomic:
                self.mark()
            try:
                for group in groups:
                    if self._rpc is not None:
                        replies.extend(self._rpc.batch(self.process, group))
                        continue
                    self.process.stdin.write(b"".join(line for _, line in group))
                    self.process.stdin.flush()
                    replies.extend(self._read_reply(op) for op, _ in group)
                if atomic:
                    failed = any(not r["ok"] for r in replies)
                    if layered:
                        (self.rollback if failed else self.release)(point)
                    else:
                        if failed:
                            self.rewind()
                        self.unmark()
            except BaseException:
                # The number of replies still in flight may be unknown.
                # Close rather than mistake one for a later operation.
                self.close()
                raise
        return replies

    def checked(self, op, **args):
        """Send one request like call(), and raise ToolError if it fails."""
        result = self.call(op, **args)
        if not result["ok"]:
            raise ToolError(op, result)
        return result

    @staticmethod
    def _command_fields(cmd, stdin, options):
        if isinstance(cmd, (list, tuple)):
            if "argv" in options:
                raise ValueError("specify argv once")
            options["argv"] = cmd
        elif cmd is not None:
            options["cmd"] = cmd
        if isinstance(stdin, bytes):
            options["stdin"] = base64.b64encode(stdin).decode("ascii")
            options["stdin_base64"] = True
        elif stdin is not None:
            options["stdin"] = stdin
        return options

    def _invoke(self, op, cmd, stdin, options):
        return self.call(op, **self._command_fields(cmd, stdin, options))

    def exec(self, cmd=None, *, stdin=None, **options):
        """A shell string or direct argv. Pass cwd relative to the workspace.

        In a VM opened with remember=True, the option remember=True loads the
        saved result of a slow command that already ran after the same history.
        """
        return self._invoke("exec", cmd, stdin, options)

    def exec_many(self, commands, *, stop_on_error=True, atomic=True, dry_run=False,
                  timeout_ms=10000, limit=16384, capture="head", base64=False):
        """One ordered group with fresh processes and one elapsed-time budget.

        Accept 1-128 shell strings, argv lists or dicts with cmd/argv, cwd,
        env and stdin. The returned results cover the attempted prefix only.
        A failed command rolls back the full guest by default. dry_run always
        rolls back. Each stream gets min(limit, 262144 // count - 40) bytes.
        """
        from sdk.jobs import command_list
        if any(type(x) is not bool for x in (stop_on_error, atomic, dry_run, base64)):
            raise ValueError("use boolean flags")
        if dry_run and not atomic:
            raise ValueError("dry_run requires atomic execution")
        steps = [self._command_fields(cmd, options.pop("stdin", None), options)
                 for cmd, options in command_list(commands, 1, 128)]
        return self.call("exec_many", commands=steps, stop_on_error=stop_on_error,
                         atomic=atomic, dry_run=dry_run, timeout_ms=timeout_ms,
                         limit=limit, capture=capture, base64=base64)

    def run_steps(self, steps, *, stop_on_error=True, atomic=True, dry_run=False,
                  timeout_ms=10000, limit=16384, capture="head", base64=False):
        """One ordered guest request for files, fresh commands and interpreter cells.

        Specify op on each step. Input bytes are encoded automatically. The
        top-level base64 option encodes every output. Files read from offset,
        command streams use capture. Rollback includes resident processes.
        """
        from sdk.jobs import tool_steps
        if any(type(x) is not bool for x in (stop_on_error, atomic, dry_run, base64)):
            raise ValueError("use boolean flags")
        if dry_run and not atomic:
            raise ValueError("dry_run requires atomic execution")
        return self.call("run_steps", steps=tool_steps(steps), stop_on_error=stop_on_error,
                         atomic=atomic, dry_run=dry_run, timeout_ms=timeout_ms,
                         limit=limit, capture=capture, base64=base64)

    def exec_bytes(self, cmd, *, stdin=b"", cwd="", env=None, limit=262144,
                   timeout_ms=10000, capture="head"):
        """Like exec, with byte streams in both directions and a 256 KiB default limit."""
        fields = {"argv":cmd} if isinstance(cmd, (list, tuple)) else {"cmd":cmd}
        if env is not None:
            fields["env"] = env
        return self._bytes_call("exec", stdin.encode() if isinstance(stdin, str) else stdin,
                                cwd=cwd, limit=limit, timeout_ms=timeout_ms, capture=capture, **fields)

    def trial(self, command, *, language="exec", **options):
        """Run one command, cell or steps group and roll back the guest, even on failure."""
        if DARWIN and not self.checkpoints:
            raise NotImplementedError("native macOS trials require checkpoints=True")
        from sdk.rollouts import trial
        return trial(self, command, language, False, options)

    def job(self, slot=1):
        """Reference a service slot, including one in a restored VM."""
        from sdk.jobs import Job
        return Job(self, slot)

    def jobs(self):
        """List reserved job slots, including completed jobs with retained logs."""
        return self.checked("jobs")["jobs"]

    def _has_tools(self):
        if not self.system:
            return not DARWIN
        info = self.info()
        return info.get("serial_port") == "agent" and info["port_connected"]

    def popen(self, command, *, cwd="", env=None, slot=0):
        """Run a guest command with live pipes. Use as a context manager to release its slot."""
        if not DARWIN and not self._has_tools():
            raise NotImplementedError("process pipes require a Linux agent guest")
        return Process.start(self, command, cwd=cwd, env=env, slot=slot)

    def processes(self):
        """Return open pipe handles and the byte counts delivered through each one."""
        return self.checked("processes")["processes"]

    def attach_process(self, process):
        """Address an existing pipe handle, including one in a restored VM."""
        return Process(self, process)

    def _process_call(self, process, method, *args, **options):
        handle = self.attach_process(process)
        result = getattr(handle, method)(*args, **options)
        return handle.slot, result

    def lsp(self, command, **options):
        """Start and initialize a language server over guest-only process pipes."""
        return LanguageServer.start(self, command, **options)

    def attach_lsp(self, process, *, cwd="", **options):
        """Address an already initialized server after restoring a VM."""
        return LanguageServer(self.attach_process(process), cwd, **options)

    def _language_call(self, server, method, *args, **options):
        if server.vm is not self:
            raise ValueError("language server belongs to another VM")
        return getattr(server, method)(*args, **options)

    def start_job(self, cmd, *, slot=1, stdin=None, **options):
        """Launch a guest process tree. Use the handle as a context manager for cleanup."""
        job = self.job(slot)
        r = self._invoke("job_start", cmd, stdin, {**options, "slot": slot})
        if not r["ok"]:
            raise ToolError("job_start", r)
        return job

    def parallel(self, commands, **options):
        """Run up to eight guest jobs together in waves. Each result gets its own log tail."""
        from sdk.jobs import parallel
        return parallel(self, commands, **options)

    def advance(self, milliseconds):
        """Let processes run for a bounded guest interval without spawning a command."""
        if self.system and not self._has_tools():
            raise NotImplementedError("advance requires an agent guest")
        if type(milliseconds) is not int or not 1 <= milliseconds <= 120000:
            raise ValueError("use 1-120000 milliseconds")
        return self.checked("advance", timeout_ms=milliseconds)

    def balloon(self, target_mib, *, wait_ms=0):
        """Ask the guest to give up this much of its configured RAM, or zero to return it.

        A nonzero wait advances an agent guest until the driver reports the
        requested size. A timeout leaves the request in force. Whole-system
        guests use console() or keep_running() to advance without losing output.
        Sizes and counters from the driver are in 4 KiB pages.
        """
        if DARWIN:
            raise NotImplementedError("Virtio memory ballooning requires Linux")
        if type(target_mib) is not int or not 0 <= target_mib <= self.memory:
            raise ValueError("use a non-negative balloon size within the configured RAM")
        if type(wait_ms) is not int or not 0 <= wait_ms <= 120000 or (wait_ms and self.system):
            raise ValueError("use wait_ms from 0 to 120000 on agent guests or 0 on systems")
        with self._lock:
            status = self.checked("balloon", target_mib=target_mib)["balloon"]
            deadline = time.monotonic() + wait_ms/1000
            while wait_ms and status["actual_pages"] != target_mib*256:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("guest balloon has not reached the requested size")
                self.advance(max(1, min(25, int(left*1000))))
                status = self.info()["balloon"]
            return status

    def keep_running(self, *, slice_ms=10):
        """Run jobs between calls. Native macOS VMs already run continuously."""
        return Runner(self, slice_ms, continuous=DARWIN)

    def wait_port(self, port, *, timeout_ms=5000):
        """Wait for a TCP listener on 127.0.0.1 inside this VM."""
        r = self.call("wait_port", port=port, timeout_ms=timeout_ms)
        if r["timed_out"]:
            raise TimeoutError(f"guest port {port} did not become ready")
        if not r["ok"]:
            raise ToolError("wait_port", r)
        return r

    def tcp(self, port, data=b"", **options):
        """Send a bounded request to an in-guest listener, half-close, and read to EOF."""
        return self._invoke("tcp", None, data, {**options, "port": port})

    def tcp_bytes(self, port, data=b"", *, timeout_ms=10000, limit=262144):
        """A single guest TCP exchange with binary input and output."""
        return self._bytes_call("tcp", data, port=port, timeout_ms=timeout_ms, limit=limit)

    def connect(self, port, *, timeout_ms=5000):
        """A resumable connection to TCP 127.0.0.1 inside this guest."""
        if not DARWIN and not self._has_tools():
            raise NotImplementedError("persistent loopback requires a connected agent")
        return Connection.connect(self, port, timeout_ms)

    def connection(self, connection):
        """Reference a stream by ID, including one inherited by a branch."""
        return Connection(self, connection)

    def connections(self):
        """List open streams and their guest byte counters."""
        return self.checked("connections")["connections"]

    def _connection_call(self, connection, method, *args, **options):
        return getattr(self.connection(connection), method)(*args, **options)

    def http(self, port, path="/", **options):
        """Send one HTTP/1.1 request over the guest's loopback interface."""
        from sdk.jobs import request
        return request(self, port, path, **options)

    def python(self, source, **options):
        """Evaluate a Python cell. forked=True copies the single-threaded interpreter.

        The child inherits imports and variables. Guest files and open file
        descriptions remain shared. Use trial() for a whole-VM rollback.
        """
        return self.call("python", source=source, **options)

    def javascript(self, source, **options):
        """Evaluate a Node.js cell and await its returned promise inside the VM."""
        return self.call("javascript", source=source, **options)

    def shell(self, source, **options):
        """Source a script in a resident /bin/sh, or use forked=True for a subshell.

        The subshell inherits variables and cwd. File changes persist.
        """
        return self.call("shell", source=source, **options)

    def cell_close(self):
        """End the resident interpreter and its descendants. Preserve files."""
        return self.checked("cell_close")

    def term_open(self, cmd=("/bin/sh", "-i"), *, stdin=None, **options):
        """Start the single interactive PTY. Poll while running is true."""
        return self._invoke("term_open", cmd, stdin, options)

    def term_io(self, data=None, **options):
        """Send bytes, resize or drain the PTY. Check input_bytes before resending."""
        return self._invoke("term_io", None, data, options)

    def term_close(self):
        """Discard unread output and end all guest processes in the terminal."""
        return self.checked("term_close")

    def write(self, path, data):
        """Replace a file with text or bytes. The directory must exist."""
        if isinstance(data, bytes):
            if not DARWIN:
                result = self._file_bytes("write", data, path=path)
                result["stdout"] = result["stdout"].decode("utf-8", "replace")
                return result
            return self.checked("write", path=path, base64=True,
                                data=base64.b64encode(data).decode("ascii"))
        return self.checked("write", path=path, data=data)

    def apply(self, actions, *, atomic=True, check="", dry_run=False, timeout_ms=10000,
              limit=16384, capture="head"):
        """Change up to 128 paths in order. A check or dry run requires whole-VM rollback.

        Returns the result even on failure. With atomic=False, completed actions stand.
        Actions are write(path, data, mode?), mkdir(path, parents?), move(path, to)
        and remove(path). Writes accept bytes or text. Modes are integers up to 0o777.
        """
        if DARWIN:
            raise NotImplementedError("grouped workspace mutations require Linux")
        if type(atomic) is not bool or type(dry_run) is not bool or not isinstance(check, str):
            raise ValueError("use booleans for atomic and dry_run and a string for check")
        if not atomic and (check or dry_run):
            raise ValueError("check and dry_run require atomic mode")
        allowed = {"write": {"data", "mode"}, "mkdir": {"parents"}, "move": {"to"}, "remove": set()}
        packed = []
        for a in actions:
            if len(packed) == 128 or not isinstance(a, Mapping):
                raise ValueError("provide 1-128 workspace actions")
            rec = dict(a)
            kind = rec.get("kind")
            if (not isinstance(kind, str) or kind not in allowed or not isinstance(rec.get("path"), str)
                    or rec.keys() - {"path", "kind"} - allowed[kind]):
                raise ValueError("invalid workspace action, path or fields")
            if kind == "write":
                data = rec.get("data")
                if isinstance(data, bytes):
                    rec.update(data=base64.b64encode(data).decode("ascii"), base64=True)
                elif not isinstance(data, str):
                    raise ValueError("write requires text or bytes")
                if "mode" in rec and (type(rec["mode"]) is not int or not 0 <= rec["mode"] <= 0o777):
                    raise ValueError("mode must be a permission mask between 0 and 0o777")
            if kind == "move" and not isinstance(rec.get("to"), str):
                raise ValueError("move requires a destination path")
            if "parents" in rec and type(rec["parents"]) is not bool:
                raise ValueError("parents must be a boolean")
            packed.append(rec)
        if not packed:
            raise ValueError("provide 1-128 workspace actions")
        return self.call("apply", actions=packed, atomic=atomic, check=check, dry_run=dry_run,
                         timeout_ms=timeout_ms, limit=limit, capture=capture)

    def write_many(self, files, *, atomic=True):
        """One guest call for a mapping of relative paths to text or bytes."""
        if not isinstance(files, Mapping):
            raise TypeError("expected a mapping of paths to file data")
        result = self.apply((dict(kind="write", path=p, data=d) for p, d in files.items()),
                            atomic=atomic)
        if not result["ok"]:
            raise ToolError("apply", result)
        return result

    def read(self, path, *, offset=0, limit=262144, binary=False):
        """Read a file from offset to its end. Raise ToolError instead of returning a part of it."""
        if binary and not DARWIN:
            result = self._file_bytes("read", path=path, offset=offset, limit=limit)
        else:
            result = self.checked("read", path=path, offset=offset, limit=limit, base64=binary)
        if result["stdout_truncated"]:
            raise ValueError("partial read, use call('read', ...) to page through the file")
        return base64.b64decode(result["stdout"]) if binary and DARWIN else result["stdout"]

    def original(self, path, *, offset=0, limit=262144, binary=False):
        """Read a regular file from the immutable workspace input."""
        if DARWIN:
            raise NotImplementedError("reading the immutable layer requires Linux")
        call = self._file_bytes if binary else self.checked
        result = call("original", path=path, offset=offset, limit=limit)
        if result["stdout_truncated"]:
            raise ValueError("partial read, use call('original', ...) to page through the file")
        return result["stdout"]

    def readlink(self, path, *, original=False, binary=False):
        """Inspect a workspace symlink as data. Never follows the link."""
        if DARWIN:
            raise NotImplementedError("workspace symlink inspection requires Linux")
        call = self._file_bytes if binary else self.checked
        return call("original_link" if original else "readlink", path=path)["stdout"]

    def read_many(self, paths, *, limit=16384, binary=False):
        """One guest round trip for up to 128 files. Refuse partial data."""
        if isinstance(paths, (str, bytes)):
            raise TypeError("expected an iterable of paths")
        paths = list(paths)
        if not 1 <= len(paths) <= 128 or len(set(paths)) != len(paths):
            raise ValueError("provide 1-128 distinct paths")
        result = self.call("read_many", paths=paths, limit=limit, base64=binary)
        if "files" not in result:
            raise RuntimeError(result.get("error", "read_many failed"))
        data = {}
        for item in result["files"]:
            path = item["path"]
            if "error" in item:
                raise RuntimeError(f"{path}: {item['error']}")
            if item["truncated"]:
                raise ValueError(f"{path}: partial read, reduce the group or use offset reads")
            value = item.get("stdout", "")
            data[path] = base64.b64decode(value) if binary else value
        return data

    def edit(self, path, old, new):
        """Replace old with new in a text file. The old text must occur exactly once."""
        return self.checked("edit", path=path, old=old, data=new)

    def patch(self, edits, *, check="", dry_run=False, timeout_ms=10000, limit=16384,
              capture="head"):
        """Apply ordered {path, old, data} replacements, undoing the VM if any check fails."""
        edits = list(edits)
        if not 1 <= len(edits) <= 64 or any(
                not isinstance(e, dict) or set(e) != {"path", "old", "data"}
                or not all(isinstance(v, str) for v in e.values()) for e in edits):
            raise ValueError("provide 1-64 edits with text fields path, old and data")
        if not isinstance(check, str) or type(dry_run) is not bool:
            raise ValueError("check must be a shell string and dry_run must be a boolean")
        if not DARWIN:
            return self.call("patch", edits=edits, check=check, dry_run=dry_run,
                             timeout_ms=timeout_ms, limit=limit, capture=capture)
        # A separate, named Mac mark leaves any user-created mark intact.
        from secrets import token_hex
        name = "patch-" + token_hex(16)
        with self._lock:
            def checkpoint(op):
                reply = self._exchange(op, {"name": name})
                if not reply["ok"]:
                    raise ToolError(op, reply)
            checkpoint("mark")
            commit = checked = False
            completed = 0
            try:
                for e in edits:
                    result = self.call("edit", **e)
                    if not result["ok"]:
                        break
                    completed += 1
                if result["ok"] and check:
                    checked = True
                    result = self.exec(check, timeout_ms=timeout_ms, limit=limit, capture=capture)
                commit = result["ok"] and not dry_run
            finally:
                try:
                    if not commit:
                        checkpoint("rewind")
                    checkpoint("unmark")
                except BaseException:
                    self.close()
                    raise
            result["patch"] = dict(completed=completed, committed=commit, checked=checked)
            if completed != len(edits):
                result["patch"]["failed_index"] = completed
            return result

    def find(self, glob="*", *, path="", **options):
        """One bounded page of workspace entries. Globs match basenames."""
        if DARWIN:
            raise NotImplementedError("native file discovery requires Linux KVM")
        return self.checked("find", path=path, glob=glob, **options)["scan"]

    def changes(self, glob="*", **options):
        """One page of changed paths relative to the original input, including dotfiles."""
        if DARWIN:
            raise NotImplementedError("workspace change tracking requires Linux")
        return self.checked("changes", glob=glob, **options)["scan"]

    def export_changes(self, *, glob="*", exclude=".git", max_bytes=8 << 20, max_files=4096,
                       quiesce=True):
        """Read a bounded change set. Temporarily pause jobs and the interpreter by default.

        Docker containers live outside these groups. Stop container writers separately.
        """
        if DARWIN:
            raise NotImplementedError("workspace change tracking requires Linux")
        from sdk.changes import capture
        if type(quiesce) is not bool:
            raise ValueError("use a boolean quiesce flag")
        with self._lock:
            if quiesce:
                self.checked("quiesce")
            try:
                return capture(self, glob=glob, exclude=exclude, max_bytes=max_bytes, max_files=max_files)
            finally:
                if quiesce:
                    self.checked("thaw")

    def diff(self, *, context=3, object_format="sha1", **options):
        """Return a Git patch as data. Never writes to or runs tools in the host project."""
        return self.export_changes(**options).diff(context=context, object_format=object_format)

    def search(self, query, *, path="", glob="*", **options):
        """One hit per matching line, with 1-based byte columns and clipped text."""
        if DARWIN:
            raise NotImplementedError("native text search requires Linux KVM")
        return self.checked("search", path=path, query=query, glob=glob, **options)["scan"]

    @property
    def containers(self):
        """Control the explicitly enabled guest Docker daemon."""
        from sdk.containers import Containers
        return Containers(self)

    def _save(self, op, name, warmup, timeout_ms, durable, warmup_op, precise, incremental,
              track_changes=False):
        if (self.system or self.link_side) and warmup is not None:
            raise ValueError("warmups require an agent guest without a private link")
        opts = self._training(warmup, timeout_ms, warmup_op, precise)
        if type(durable) is not bool or (DARWIN and not durable):
            raise ValueError("durable=False applies to Linux checkpoints only")
        if type(incremental) is not bool or (DARWIN and not incremental):
            raise ValueError("incremental=False applies to Linux checkpoints only")
        if type(track_changes) is not bool or (track_changes and (DARWIN or not durable)):
            raise ValueError("track_changes requires a durable Linux checkpoint")
        if not DARWIN:
            opts.update(durable=durable, incremental=incremental, track_changes=track_changes)
        return self.checked(op, name=name, **opts)

    def snapshot(self, name, *, warmup=None, warmup_op="exec", precise=True,
                 timeout_ms=10000, durable=True, incremental=True, track_changes=False):
        """Save a standalone VM checkpoint. Incremental RAM reuse is automatic on Linux.

        A shell or resident cell warmup runs in a discarded copy. Incremental
        checkpoints may inherit that list of pages without replaying the
        warmup. With incremental=False, write fresh RAM extents and drop
        inherited page hints even on reflink filesystems.
        For frequent saves of a large fresh VM, track_changes=True requests
        dirty logging until the next save, trim or mark. This trades more
        expensive guest writes for less snapshot work. Check reply["tracking"].
        """
        return self._save("snapshot", name, warmup, timeout_ms, durable, warmup_op, precise,
                          incremental, track_changes)

    def begin_snapshot(self, name, *, warmup=None, warmup_op="exec", precise=True,
                       timeout_ms=10000, incremental=True, track_changes=False):
        """Capture now and finish the durable save in the background.

        The VM may continue or close immediately. Call pending.result() or
        await pending to receive the Snapshot and surface any storage error.
        """
        if DARWIN:
            raise NotImplementedError("background checkpoint publication requires Linux")
        from sdk.commit import stage_snapshot
        if (self.system or self.link_side) and warmup is not None:
            raise ValueError("warmups require an agent guest without a private link")
        opts = self._training(warmup, timeout_ms, warmup_op, precise)
        if type(incremental) is not bool or type(track_changes) is not bool:
            raise ValueError("incremental and track_changes must be boolean")
        opts.update(incremental=incremental, track_changes=track_changes)
        destination = Snapshot(self.image, name, self.memory, self.cpus, self.workspace,
                               self.volume, self.docker, self.kernel, self.system, self.link_side, self.drives)
        return stage_snapshot(self, destination, opts)

    def save_volume(self, name):
        """Publish the current /data filesystem under a new immutable name."""
        return self.checked("save_volume", name=name)

    def restore(self, name):
        """Replace the VM with a named snapshot of the same configuration."""
        return self.checked("restore", name=name)

    def info(self):
        """Current configuration and lifecycle state, without running a guest tool."""
        return json.loads(self.checked("info")["stdout"])

    def metrics(self):
        """Read Linux controller time and available KVM counters without entering the guest."""
        if DARWIN:
            raise NotImplementedError("KVM metrics require Linux")
        return json.loads(self.checked("metrics")["stdout"])

    def pause(self):
        """Stop the virtual CPUs until resume()."""
        return self.checked("pause")

    def resume(self):
        """Continue after pause()."""
        return self.checked("resume")

    def park(self, name, *, warmup=None, warmup_op="exec", precise=True, timeout_ms=10000, durable=True, incremental=True):
        """Save, then release the KVM instance. Use restore(name) to resume it."""
        return self._save("park", name, warmup, timeout_ms, durable, warmup_op, precise, incremental)

    def boot(self):
        """Start a new VM with the same settings after stop()."""
        return self.checked("boot")

    def stop(self):
        """Discard the VM and keep this session open for boot() or restore()."""
        return self.checked("stop")

    def delete(self, name):
        """Delete a named snapshot of this configuration."""
        return self.checked("delete", name=name)

    def snapshots(self):
        """List only on-disk checkpoints compatible with this configuration."""
        if DARWIN:
            raise NotImplementedError("KVM snapshot inventory requires Linux")
        return [s for s in Snapshot.list(self.image)
                if (s.memory, s.cpus, s.workspace, s.volume, s.docker, s.kernel, s.system, s.link_side, s.drives) ==
                (self.memory, self.cpus, self.workspace, self.volume, self.docker, self.kernel,
                 self.system, self.link_side, self.drives)]

    def mark(self):
        """Create one volatile rollback point for this session."""
        return self.checked("mark")

    def rewind(self):
        """Undo changes since mark(), or since the last snapshot restore."""
        return self.checked("rewind")

    def unmark(self):
        """Release the rollback point, retaining current guest state."""
        return self.checked("unmark")

    def create_savepoint(self):
        """Return the ticket for a new VM rollback point. Finish the newest ticket first."""
        return self.checked("savepoint")["ticket"]

    def rollback(self, ticket):
        """Restore the newest savepoint and remove it, preserving outer levels."""
        if type(ticket) is not int or not 1 <= ticket <= 2147483647:
            raise ValueError("expected a positive savepoint ticket")
        return self.checked("rollback", ticket=ticket)

    def release(self, ticket):
        """Remove the newest savepoint and retain changes within its parent."""
        if type(ticket) is not int or not 1 <= ticket <= 2147483647:
            raise ValueError("expected a positive savepoint ticket")
        return self.checked("release", ticket=ticket)

    def _enter_point(self):
        ticket = self.create_savepoint()
        self._managed_points.append(ticket)
        return ticket

    def _leave_point(self, ticket, keep):
        try:
            if self._managed_points.pop() != ticket:
                raise RuntimeError("unbalanced savepoint context")
            (self.release if keep else self.rollback)(ticket)
        except BaseException:
            self.close()
            raise

    @contextmanager
    def savepoint(self):
        """Hold the session lock and undo this level unless committed on a clean exit.

        Up to 16 nested levels may coexist with a regular mark. Published
        snapshots, branches and output seen by a caller survive rollback.
        """
        with self._lock:
            decision = Attempt()
            ticket = self._enter_point()
            keep = False
            try:
                yield decision
                keep = decision._commit
            finally:
                self._leave_point(ticket, keep)

    @contextmanager
    def attempt(self):
        """Undo speculative changes unless commit() is called and the block exits cleanly.

        Hold the session lock until exit. Output already returned and separately
        published files or branches are outside the scope of a VM rewind.
        """
        with self._lock:
            ticket = Attempt()
            self.mark()
            self._attempt_active = True
            keep = False
            try:
                yield ticket
                keep = ticket._commit
            finally:
                self._attempt_active = False
                try:
                    if not keep:
                        self.rewind()
                    self.unmark()
                except BaseException:
                    self.close()
                    raise

    def populate_memory(self, mib, *, offset_mib=0, workers=4):
        """Allocate a range of fresh RAM before a known memory-intensive job.

        Offsets count RAM, skipping the x86 MMIO gap. This can consume the
        full range on the host. A later guest free-page report may release
        unused pages. For a restored VM use prefetch_memory or prepare_writes.
        """
        if DARWIN:
            raise NotImplementedError("memory preparation requires Linux KVM")
        if (type(offset_mib) is not int or type(mib) is not int or offset_mib < 0
                or mib < 1 or offset_mib + mib > self.memory):
            raise ValueError("specify a positive MiB range within guest RAM")
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError("workers must be an integer from 1 to 32")
        return self.checked("populate_memory", max_mib=mib, offset_mib=offset_mib, workers=workers)

    def prefetch_memory(self, max_mib=65536, *, workers=2, resident_only=False):
        """Prepare stage-2 read translations for a large restored working set.

        Walk allocated checkpoint RAM in address order, skipping sparse holes.
        The requested budget limits bytes submitted to KVM. The returned
        prefetched_kib counts completed translations, including existing ones.
        No guest code runs. Use only if most of the heap will be touched.
        Workers are capped by the VM's vCPU count and the size of each run.
        """
        return self._prepare_memory("prefetch_memory", max_mib, workers, resident_only)

    def prepare_writes(self, max_mib, *, workers=4, resident_only=True):
        """Privately copy up to max_mib of backed RAM in a stopped restore.

        For a large write-heavy job on many CPUs. This spends RAM to reduce
        copy-on-write faults while vCPUs are running. It can also increase
        the cost of later checkpoints and rewinds. Does not advance the VM.
        private_kib counts pages prepared, including existing private copies.
        By default skip pages absent from cache at the time of the check.
        Set resident_only=False to include storage reads in preparation.
        """
        return self._prepare_memory("prepare_writes", max_mib, workers, resident_only)

    def _prepare_memory(self, op, max_mib, workers, resident_only):
        if DARWIN:
            raise NotImplementedError("memory prefetch requires Linux KVM")
        if type(max_mib) is not int or not 1 <= max_mib <= 65536:
            raise ValueError("max_mib must be an integer from 1 to 65536")
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError("workers must be an integer from 1 to 32")
        if type(resident_only) is not bool:
            raise ValueError("resident_only must be a boolean")
        return self.checked(op, max_mib=max_mib, workers=workers, resident_only=resident_only)

    def trim(self, *, share_kernel=False):
        """Reclaim free pages. Optionally share verified kernel code between fresh VMs."""
        if type(share_kernel) is not bool or (share_kernel and DARWIN):
            raise ValueError("share_kernel is a Linux-only boolean")
        return self.checked("trim", **({"share_kernel": True} if share_kernel else {}))

    def _send_fd(self, fd, opcode, op, **args):
        with self._lock:
            return self._send_fd_locked(fd, opcode, op, **args)

    def _send_fd_locked(self, fd, opcode, op, **args):
        if self._channel is None:
            raise NotImplementedError("memory file transfers require Linux")
        if self._probing and op in ("template", "trace_finish"):
            raise ValueError(f"{op} cannot publish state during a pool probe")
        socket.send_fds(self._channel, [opcode], [fd])
        result = self._checked_locked(op, **args)
        if fcntl.fcntl(fd, seals.GET) & _seals() != _seals():
            raise RuntimeError("unsealed memory file")
        return result

    @staticmethod
    def _file_args(path, max_bytes):
        if not isinstance(path, str) or not 1 <= len(path.encode()) <= 4095 or "\0" in path:
            raise ValueError("invalid workspace path")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 1 << 30:
            raise ValueError("max_bytes must be between 1 and 1073741824")

    def put(self, path, data, *, max_bytes=64 << 20):
        """Publish bytes or text in one atomic transfer. Linux only."""
        if self.system and not self._has_tools():
            raise NotImplementedError("system workspace service is not connected")
        self._file_args(path, max_bytes)
        if self._channel is None:
            raise NotImplementedError("bulk uploads require Linux")
        view = memoryview(data.encode() if isinstance(data, str) else data).cast("B")
        if view.nbytes > max_bytes:
            raise ValueError("file exceeds max_bytes")
        fd = _memfd("input")
        try:
            while view:
                n = os.write(fd, view)
                if not n:
                    raise OSError("short memory file write")
                view = view[n:]
            fcntl.fcntl(fd, seals.ADD, _seals())
            return self._send_fd(fd, b"P", "put", path=path, max_bytes=max_bytes)
        finally:
            os.close(fd)

    def open_artifact(self, path, *, max_bytes=64 << 20):
        """Receive a sealed, seekable, independent file. Close with a with block."""
        if self.system and not self._has_tools():
            raise NotImplementedError("system workspace service is not connected")
        self._file_args(path, max_bytes)
        if self._channel is None:
            raise NotImplementedError("bulk downloads require Linux")
        fd = _memfd("artifact")
        try:
            result = self._send_fd(fd, b"G", "get", path=path, max_bytes=max_bytes)
            if os.fstat(fd).st_size != result["size_bytes"]:
                raise RuntimeError("incomplete artifact")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def put_artifact(self, path, artifact, *, max_bytes=64 << 20):
        """Forward a complete sealed artifact without reading it into Python.

        The descriptor is borrowed. The caller retains the file and its
        current position, including when a guest rejects the destination.
        """
        if self.system and not self._has_tools():
            raise NotImplementedError("system workspace service is not connected")
        self._file_args(path, max_bytes)
        if self._channel is None:
            raise NotImplementedError("bulk uploads require Linux")
        if not hasattr(artifact, "fileno"):
            raise TypeError("expected a sealed artifact from open_artifact()")
        fd = os.dup(artifact.fileno())
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink or info.st_mode & 0o077
                    or info.st_uid != os.geteuid()):
                raise ValueError("expected a private, sealed memory file")
            try:
                sealed = fcntl.fcntl(fd, seals.GET)
            except OSError as exc:
                raise ValueError("expected a sealed memory file") from exc
            if sealed & _seals() != _seals():
                raise ValueError("expected a sealed memory file")
            if info.st_size > max_bytes:
                raise ValueError("file exceeds max_bytes")
            reply = self._send_fd(fd, b"P", "put", path=path, max_bytes=max_bytes)
            if reply.get("size_bytes") != info.st_size:
                raise RuntimeError("incomplete artifact upload")
            return reply
        finally:
            os.close(fd)

    def get(self, path, *, max_bytes=64 << 20):
        """Download a binary file. Use open_artifact to avoid a Python copy."""
        with self.open_artifact(path, max_bytes=max_bytes) as artifact:
            return artifact.read()

    @staticmethod
    def _training(warmup, timeout_ms, warmup_op="exec", precise=True):
        if type(precise) is not bool or (not precise and warmup is None):
            raise ValueError("precise=False requires a warmup")
        if warmup_op not in ("exec", "python", "javascript", "shell") or (warmup_op != "exec" and warmup is None):
            raise ValueError("specify exec, python, javascript or shell with a warmup")
        if warmup is None:
            return {}
        if DARWIN:
            raise NotImplementedError("trained snapshots require Linux")
        if (not isinstance(warmup, str) or not 1 <= len(warmup.encode()) <= 65535
                or "\0" in warmup or type(timeout_ms) is not int or not 1 <= timeout_ms <= 120000):
            raise ValueError("invalid warmup command or timeout")
        return {"warmup": warmup, "timeout_ms": timeout_ms, "warmup_op": warmup_op, "precise": precise}

    def template(self, *, warmup=None, warmup_op="exec", precise=True, timeout_ms=10000,
                 storage=None):
        """Freeze a VM for independent branching.

        Memory templates use sealed memfd storage. With storage="file", retain
        an unlinked read-only file in the local state filesystem. This supports
        reflink capture of large disks and trusts the host account like a named
        checkpoint. Neither option is durable after the last descriptor closes.
        Linux defaults to memory. Apple silicon requires checkpoints=True
        and uses private file descriptors with copy-on-write branches.
        """
        if DARWIN:
            self._training(warmup, timeout_ms, warmup_op, precise)
            if storage not in (None, "file"):
                raise ValueError("native macOS templates use private file storage")
            from sdk.darwin import capture
            with self._lock:
                return capture(self)
        if storage is None:
            storage = "memory"
        if self._channel is None:
            raise NotImplementedError("templates require Linux")
        if (self.system or self.link_side) and warmup is not None:
            raise ValueError("warmups require an agent guest without a private link")
        opts = self._training(warmup, timeout_ms, warmup_op, precise)
        with self._lock:
            return self._template_locked(storage=storage, **opts)

    def _template_locked(self, *, storage="memory", **opts):
        if self._probing:
            raise ValueError("template cannot publish state during a pool probe")
        # A restore can change the port. Inspect the live machine under the
        # existing session lock, including when a cluster owns that lock.
        service = False
        if self.system:
            info = json.loads(self._checked_locked("info")["stdout"])
            service = info.get("serial_port") == "agent" and info["port_connected"]
        if storage == "memory":
            fd = _memfd("template")
        elif storage == "file":
            from sdk.commit import file_template
            fd = file_template(self, opts)
        else:
            raise ValueError("template storage must be 'memory' or 'file'")
        try:
            if storage == "memory":
                self._send_fd_locked(fd, b"T", "template", **opts)
            return self._template_handle(fd, storage, service)
        except BaseException:
            os.close(fd)
            raise

    def _template_handle(self, fd, storage, service=False):
        return Template(self.image, self.memory, fd, self.workspace, self.cpus, self.docker,
                        self.volume, self.transport, self.prefetch, self.page_policy, self.kernel,
                        self.sparse_ram, self.system, self.boot_args, self.link_side, self.observe,
                        self.drives, self.clock, storage, service, self.burst_us, self.ram_readahead,
                        self.restore_policy, self.allow_hosts, self.limits)

    def _drop_log(self):
        if self._proxy is not None:
            # It would end by itself after the VMM. Nobody is left to serve.
            self._proxy.kill()
            self._proxy.wait()
            self._proxy = None
        if self._log_fd is not None:
            fd, self._log_fd = self._log_fd, None
            self._log = os.pread(fd, os.fstat(fd).st_size, 0)
            os.close(fd)

    def network_log(self):
        """Decisions of this VM's network proxy so far, oldest first.

        Each record has a time, action (allow, deny, error or close), host
        and port. It never contains paths, headers or content.
        """
        with self._lock:
            if self.allow_hosts is None:
                raise ValueError("this VM has no network access")
            fd = self._log_fd
            data = self._log if fd is None else os.pread(fd, os.fstat(fd).st_size, 0)
        return [json.loads(line) for line in data.splitlines(keepends=True) if line.endswith(b"\n")]

    def _drop_seed_ram(self):
        if self._seed_ram_fd is not None:
            fd, self._seed_ram_fd = self._seed_ram_fd, None
            os.close(fd)

    def seal_template(self):
        """Seal the initial RAM of a seedable Linux VM once, without copying guest pages.

        The source remains a live private branch. Its rewind target becomes
        this checkpoint. Finish any mark or savepoint before sealing.
        """
        with self._lock:
            if self._seed_ram_fd is None or self._probing or self._attempt_active:
                raise ValueError("seal_template requires the initial boot of a seedable VM")
            fd = os.dup(self._seed_ram_fd)
            try:
                reply = self._exchange("seal_template", {})
                if not reply["ok"]:
                    if reply.get("running") is False:
                        self._drop_seed_ram()
                    raise ToolError("seal_template", reply)
                self._drop_seed_ram()
                if (reply.get("snapshot_method") != "sealed" or reply.get("ram_written_bytes") != 0
                        or fcntl.fcntl(fd, seals.GET) & _seals() != _seals()):
                    raise RuntimeError("controller failed to seal guest RAM")
                return self._template_handle(fd, "memory")
            except BaseException:
                os.close(fd)
                raise

    def fork(self, *, storage=None):
        """Start a writable branch. Older macOS versions use a temporary named checkpoint."""
        if DARWIN:
            if storage not in (None, "memory", "file"):
                raise ValueError("unsupported native fork storage")
            from secrets import token_hex
            name = "branch-" + token_hex(16)
            child = None
            with self._lock:
                if self.checkpoints and not self._forks_checked:
                    self._forks_checked = self.info().get("templates") is True
                if self._forks_checked:
                    from sdk.darwin import Spare
                    self._spare = self._spare or Spare()
                    # The first branch starts while its template is being written, the next ones have started already.
                    prepare_next = lambda: self._spare.start(self)
                    child = self._spare.take()
                    if child is not None:
                        try:
                            child._restored(self.template, prepare_next)
                            return child
                        except (OSError, RuntimeError):
                            # That process had just ended, unless this VM has a problem.
                            if self.closed:
                                raise
                    child = Box(self.image, checkpoints=True, docker=self.docker, _mac_seed=())
                    child._restored(self.template, prepare_next)
                    return child
                if storage == "file":
                    raise NotImplementedError("this controller does not support private templates")
                self.snapshot(name)
                try:
                    try:
                        child = Box(self.image, snapshot=name, checkpoints=True, docker=self.docker)
                    finally:
                        self.delete(name)
                except BaseException:
                    if child is not None:
                        child.close()
                    raise
            return child
        if (storage in (None, "memory") and self._channel is not None and self._default_boot
                and self.info().get("layers")):
            return self._fork_early()
        with self.template(storage=storage) as seed:
            return seed.branch()

    def _fork_early(self):
        """The branch loads the boot state while this VM is still writing its changes."""
        child = self._start_fork()
        try:
            child._channel.send(b"S")
            child.checked("info")
            return child
        except BaseException as error:
            wrong = isinstance(error, (OSError, RuntimeError)) and child._exit_status() == _WRONG_BOOT_STATE
            child._kill()
            if not wrong:
                raise
            # The boot state of the image was replaced in this moment.
            with self.template() as seed:
                return seed.branch()

    def _start_fork(self):
        with self._lock:
            if self._probing:
                raise ValueError("template cannot publish state during a pool probe")
            fd = _memfd("template")
            with self._template_handle(fd, "pending") as seed:
                child = seed._branch()
                try:
                    self._send_fd_locked(fd, b"T", "template", layered=True)
                except BaseException:
                    child._kill()
                    raise
                return child

    def _exit_status(self):
        """The status of a controller that has closed its channels."""
        try:
            _wait_controller(self.process, 2000)
        except subprocess.TimeoutExpired:
            pass
        return self.process.poll()

    def _kill(self):
        self.process.kill()
        self.close()

    @property
    def closed(self):
        """Whether the session has ended."""
        return self.process.stdin.closed or self.process.poll() is not None

    def close(self):
        """End the VM and discard everything that was not saved."""
        if self._runner is not None:
            try:
                self._runner.close()
            finally:
                self._shutdown()
        else:
            self._shutdown()

    def _shutdown(self):
        with self._lock:
            self._drop_seed_ram()
            if self._rpc is not None:
                self._rpc.close()
            if self._channel is not None:
                self._channel.close()
            if self._mac_templates is not None:
                self._mac_templates.close()
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
            if self._spare is not None:
                self._spare.close()
            try:
                _wait_controller(self.process, 2000)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self._drop_log()
            self.process.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class System(Serial, Box):
    """Direct Linux boot with a private raw root disk and a COM1 or Virtio console.

    Supply a trusted kernel profile, or kernel=None for the compact system kernel.
    Up to three additional drives have independent private write layers.
    Execution advances during control calls. No host mount is attached.
    Use port="raw" for a binary serial port or port="agent" with a provisioned
    guest. shell() retains its operator console semantics. Use exec(), or
    agent_shell() for a persistent unprivileged shell.
    """

    def __init__(self, disk, *, drives=(), kernel="ubuntu", memory=None, cpus=1, snapshot=None,
                 boot_args="quiet loglevel=3 systemd.show_status=false", console="ttyS0", port=None, transport="auto",
                 sparse_ram=None, page_policy="auto", prefetch=True, disk_mode="auto", link=None, clock=None,
                 page_reporting=None, limits=None, _link_side=0,
                 _seed=None, _copy_disk=False, _trace=None, _plan=None, _cluster=False):
        if memory is None:
            memory = 512 if kernel else 128
        if type(memory) is not int or not 64 <= memory <= 65536:
            raise ValueError("whole-system memory must be 64-65536 MiB")
        super().__init__("system", volume=disk, memory=memory, cpus=cpus, snapshot=snapshot,
                         kernel=kernel, _system=True, _boot_args=boot_args, _console=console, _port=port,
                         transport=transport, page_reporting=page_reporting, limits=limits,
                         prefetch=prefetch, sparse_ram=sparse_ram, page_policy=page_policy, _seed=_seed,
                         disk_mode=disk_mode, clock=clock, _copy_disk=_copy_disk, link=link, _link_side=_link_side, _drives=drives,
                         _trace=_trace, _plan=_plan, _cluster=_cluster)

    def agent_shell(self, source, **options):
        """Run a persistent shell cell as the guest service's unprivileged account."""
        return Box.shell(self, source, **options)

    def save_disk(self, name, *, index=0):
        """Publish root (0) or an extra drive (1-3). Sync or shut down in the guest first."""
        if type(index) is not int or not 0 <= index <= len(self.drives):
            raise ValueError("drive index is not attached")
        disk = Volume(name)
        self.checked("save_volume", name=disk.name, drive=index)
        return disk


class Template:
    """Reusable RAM, CPU and device state. Children outlive both template and source."""

    def __init__(self, image, memory, fd, workspace=None, cpus=1, docker=False, volume=None,
                 transport="pipe", prefetch=True, page_policy="auto", kernel=None, sparse_ram=None,
                 system=False, boot_args="", link_side=0, observe=True, drives=(), clock=None,
                 storage="memory", service=False, burst_us=0, ram_readahead=None, restore="auto",
                 allow_hosts=None, limits=None):
        self.allow_hosts = allow_hosts
        self.limits = limits
        self.restore_policy = restore
        self.ram_readahead = ram_readahead
        self.burst_us = burst_us
        self.storage = storage
        self.service = service
        self.clock = clock
        self.link_side = link_side
        self.drives = drives
        self.observe = observe
        self.system = system
        self.boot_args = boot_args
        self.image = image
        self.memory = memory
        self.workspace = workspace
        self.cpus = cpus
        self.docker = docker
        self.volume = volume
        self.transport = transport
        self.prefetch = prefetch
        self.page_policy = page_policy
        self.kernel = kernel
        self.sparse_ram = sparse_ram
        self._file = os.fdopen(fd, "rb", buffering=0)
        self._plan = None
        self.trained_pages = 0
        self._lock = threading.Lock()

    def branch(self, *, copy_disk=False, link=None):
        """Create a new KVM instance. Use copy_disk=True to put writes in a private file.

        Both template types prefer private RAM for disk changes where supported.
        copy_disk=True uses working files and tries to share the original extents.
        """
        return self._branch(copy_disk, link)

    def _worker(self):
        """A branch about to be marked and rewound many times. Share its RAM unless told otherwise."""
        return self._branch(reuse=True)

    def _branch(self, copy_disk=False, link=None, trace=None, reuse=False):
        if link is not None and (not self.link_side or not isinstance(link, Endpoint)
                                 or link.side != self.link_side):
            raise ValueError("link endpoint does not match the template")
        if type(copy_disk) is not bool:
            raise ValueError("copy_disk must be a boolean")
        if trace is not None and (type(trace) is not bool or not self.prefetch or (self.link_side and link is None and not self.allow_hosts)):
            raise ValueError("training requires prefetch and a complete private network for linked VMs")
        with ExitStack() as descriptors:
            with self._lock:
                fd = os.dup(self._file.fileno())
                descriptors.callback(os.close, fd)
                plan = None
                if trace is None and self._plan is not None:
                    plan = os.dup(self._plan.fileno())
                    descriptors.callback(os.close, plan)
            options = dict(memory=self.memory, cpus=self.cpus, kernel=self.kernel, _seed=(fd, self.storage),
                           _trace=trace, _plan=plan,
                           _copy_disk=copy_disk, link=link, _link_side=self.link_side,
                           sparse_ram=self.sparse_ram, transport=self.transport,
                           prefetch=self.prefetch, page_policy=self.page_policy, clock=self.clock,
                           limits=self.limits)
            if self.system:
                child = System(self.volume, drives=self.drives, boot_args=self.boot_args, **options)
            else:
                child = Box(self.image, workspace=self.workspace, docker=self.docker,
                            volume=self.volume, allow_hosts=self.allow_hosts, observe=self.observe, ram_readahead=self.ram_readahead,
                            restore="shared" if reuse and self.restore_policy == "auto" else self.restore_policy,
                            burst_us=0 if trace is not None else self.burst_us, **options)
        if self.storage == "pending":
            return child # the caller completes the template
        try:
            # Confirm successful creation without resuming processes in a
            # captured terminal. System guests receive a VMGenID interrupt.
            child.checked("info")
        except BaseException:
            child.close()
            raise
        return child

    def _duplicate(self, *, hints=True):
        with self._lock:
            other = Template(self.image, self.memory, os.dup(self._file.fileno()),
                             self.workspace, self.cpus, self.docker, self.volume,
                             self.transport, self.prefetch, self.page_policy, self.kernel,
                             self.sparse_ram, self.system, self.boot_args, self.link_side,
                             self.observe, self.drives, self.clock, self.storage, self.service, self.burst_us,
                             self.ram_readahead, self.restore_policy, self.allow_hosts, self.limits)
            try:
                if hints and self._plan is not None:
                    other._plan = os.fdopen(os.dup(self._plan.fileno()),"rb",buffering=0)
                    other.trained_pages = self.trained_pages
                return other
            except BaseException:
                other.close()
                raise

    def _capture(self, vm, result):
        import inspect
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("use AsyncTemplate.trained for an async callback")
        if result is False or (isinstance(result,dict) and result.get("ok") is False):
            raise ValueError("template exercise failed")
        fd = _memfd("working-set")
        try:
            reply = vm._send_fd(fd, b"H", "trace_finish")
            self._plan = os.fdopen(fd,"rb",buffering=0)
        except BaseException:
            os.close(fd)
            raise
        self.trained_pages = reply["hint_pages"]

    def trained(self, exercise, *, precise=True):
        """Learn a real sequence of calls on a disposable branch.

        The trusted Python callback receives a private VM and runs once. Raise
        on failure. The returned template shares the unchanged backing file with
        this one, and has a separate, bounded list of page numbers for prefetch.
        """
        if type(precise) is not bool:
            raise ValueError("precise must be a boolean")
        trained = self._duplicate(hints=False)
        try:
            with trained._branch(trace=precise) as trial:
                trained._capture(trial, exercise(trial))
            return trained
        except BaseException:
            trained.close()
            raise

    def rollouts(self, size=1, *, language="exec", warmup=None, timeout_ms=10000):
        """Fixed workers for one trust domain. Rewind to the sealed seed after each trial."""
        from sdk.rollouts import Rollouts
        return Rollouts(self, size, language, warmup, timeout_ms)

    def sessions(self, size=1, *, probe=":"):
        """Reusable interactive VMs within one trust domain. Rewind on clean return.

        A prepared controller serves multiple checkouts. Use pool() instead
        when each guest must have a fresh VM process. An optional command
        or trusted callback runs before the first checkout and is rolled back.
        """
        from sdk.sessions import Sessions
        return Sessions(self, size, probe)

    def pool(self, size, *, warmup=":", probe=None):
        """Keep single-use branches ready for checkout.

        Run the optional trusted probe (command or callback) and rewind its
        changes before running the warmup command. Warmup changes persist.
        Systems without a ready tool service support only a callback probe.
        """
        return Pool(self, size, warmup, probe)

    def close(self):
        """Prevent new branches. Existing ones continue."""
        with self._lock:
            self._file.close()
            if self._plan is not None:
                self._plan.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
