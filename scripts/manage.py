#!/usr/bin/env python3
"""Trusted operator commands. All workload commands execute in a guest."""
import argparse
import json
import os
import select
import termios
import tty
from pathlib import Path
import re
import sys
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box, Cluster, ClusterSnapshot, Profile, Snapshot, System, Volume, __version__


def configure():
    parser = argparse.ArgumentParser(prog="bloodbox", description="Experimental microVM sandbox",
        epilog="""Use bloodbox run IMAGE 'command', serve IMAGE [SNAPSHOT], mcp IMAGE [SNAPSHOT] [--tools NAME,...],
doctor IMAGE, or pack NAME REPO [REV] for the VM, controller and workspace commands.
Use direct IMAGE to build an optional read-only EROFS image named IMAGE-dax.""")
    parser.add_argument("--version", action="version", version=f"bloodbox {__version__} linux/x86_64")
    commands = parser.add_subparsers(dest="resource", required=True)
    commands.add_parser("images", help="List installed Linux root images")
    kernel = commands.add_parser("kernel", help="List or import x86-64 Linux kernel profiles")
    actions = kernel.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    add = actions.add_parser("import", help="Import a trusted boot-protocol 2.12+ bzImage")
    add.add_argument("name")
    add.add_argument("path", type=Path)
    add.add_argument("--module", type=Path, action="append", default=[],
                     help="Trusted, uncompressed .ko in dependency order. May be repeated")
    add.add_argument("--boot-initrd", type=Path,
                     help="Optional trusted initramfs for full-system boots only")
    system = commands.add_parser("system", help="Boot a Linux root disk on a COM1 or Virtio console")
    actions = system.add_subparsers(dest="action", required=True)
    for action in ("console", "run", "exec", "mcp"):
        sub = actions.add_parser(action)
        sub.add_argument("disk", help="Name of an imported raw root disk")
        sub.add_argument("--console", choices=("ttyS0", "hvc0"), default="ttyS0")
        sub.add_argument("--drive", action="append", default=[], metavar="NAME",
                         help="Add an independent private disk, up to three in order")
        sub.add_argument("--disk-mode", choices=("auto", "file", "memory"), default="auto",
                         help="Keep private disk writes in working files or host RAM")
        sub.add_argument("--clock", choices=("active", "wall"), default="active")
        if action == "mcp":
            sub.add_argument("--boot-timeout-ms", type=int, default=180000)
            sub.add_argument("--tools", help="Comma-separated list of MCP tool names to enable")
        elif action == "exec":
            sub.add_argument("command", help="Shell command for the unprivileged guest service")
            sub.add_argument("--timeout-ms", type=int, default=30000)
            sub.add_argument("--boot-timeout-ms", type=int, default=180000)
        elif action == "run":
            sub.add_argument("command", help="Shell command for a trusted bloodbox console fixture")
            sub.add_argument("--timeout-ms", type=int, default=30000)
            sub.add_argument("--poweroff", action="store_true",
                             help="Request a clean guest poweroff before saving disks or state")
        else:
            sub.add_argument("--reboots", type=int, default=0, metavar="N",
                             help="Honor up to N guest reset requests while attached")
        kernels = sub.add_mutually_exclusive_group()
        kernels.add_argument("--fast", action="store_true", help="Use the compact system kernel")
        kernels.add_argument("--kernel", default="ubuntu")
        sub.add_argument("--cpus", type=int, default=1)
        sub.add_argument("--memory", type=int, metavar="MIB")
        sub.add_argument("--boot-args", help="Extra kernel arguments for a fresh boot")
        sub.add_argument("--snapshot", help="Restore a matching checkpoint")
        if action == "mcp":
            continue
        sub.add_argument("--save-disk", help="Publish the private root drive under a new name")
        sub.add_argument("--save-drive", action="append", nargs=2, default=[], metavar=("INDEX", "NAME"),
                         help="Publish an attached drive by index (1, 2 or 3)")
        sub.add_argument("--save", help="Save a resumable checkpoint before disconnecting")
    tune = commands.add_parser("tune", help="Train a reusable restore profile on a clean guest")
    tune.add_argument("image")
    tune.add_argument("--memory", type=int, default=64, metavar="MIB")
    tune.add_argument("--cpus", type=int, default=1)
    tune.add_argument("--warmup", default=":", help="Guest command to profile on a disposable restore")
    tune.add_argument("--timeout-ms", type=int, default=10000)
    tune.add_argument("--clear", action="store_true", help="Delete the profile instead of training")
    volume = commands.add_parser("volume", help="Manage immutable guest data and boot disks")
    actions = volume.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for action in ("import", "export"):
        sub = actions.add_parser(action, help=f"{action.title()} a disk without mounting it")
        sub.add_argument("name")
        sub.add_argument("path", type=Path)
        sub.add_argument("--format", choices=("raw", "qcow2"), default="raw")
    seed = actions.add_parser("seed", help="Build a private cloud-init NoCloud volume")
    seed.add_argument("name")
    source = seed.add_mutually_exclusive_group(required=True)
    source.add_argument("--user-data", type=Path)
    source.add_argument("--agent", action="store_true", help="Install the systemd guest agent")
    seed.add_argument("--vmgenid", type=Path, help="Trusted matching guest vmgenid.ko for --agent")
    seed.add_argument("--instance-id")
    seed.add_argument("--hostname")
    seed.add_argument("--network-config", type=Path)
    seed.add_argument("--vendor-data", type=Path)
    for action in ("create", "show", "delete"):
        sub = actions.add_parser(action)
        sub.add_argument("name")
        if action == "create":
            sub.add_argument("--size", type=int, default=512, metavar="MIB")
    group = commands.add_parser("cluster", help="Manage coordinated VM and network checkpoints")
    actions = group.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for action in ("create", "show", "run", "delete", "verify"):
        sub = actions.add_parser(action)
        sub.add_argument("name")
        if action in ("create", "run"):
            sub.add_argument("--timeout-ms", type=int, default=10000)
        if action == "create":
            sub.add_argument("--node", nargs=2, metavar=("NAME", "IMAGE"), action="append", required=True)
            sub.add_argument("--setup", nargs=2, metavar=("NAME", "COMMAND"), action="append", default=[])
            sub.add_argument("--memory", type=int, metavar="MIB")
            sub.add_argument("--cpus", type=int, default=1)
            sub.add_argument("--kernel")
        if action == "run":
            sub.add_argument("node")
            sub.add_argument("command")
            sub.add_argument("--save", help="Save the entire group after a successful command")
    snap = commands.add_parser("snapshot", help="Create and reuse immutable VM checkpoints")
    actions = snap.add_subparsers(dest="action", required=True)
    actions.add_parser("list").add_argument("--image")
    for action in ("create", "show", "run", "delete", "clone", "verify", "diff"):
        sub = actions.add_parser(action)
        sub.add_argument("image")
        sub.add_argument("name")
        if action not in ("show", "delete"):
            sub.add_argument("--clock", choices=("active", "wall"), default="active")
            sub.add_argument("--disk-mode", choices=("auto", "file", "memory"), default="auto",
                             help="Select the write layer for attached disks")
        if action == "run":
            sub.add_argument("command", help="Shell command to run on a disposable branch")
        if action == "clone":
            sub.add_argument("destination")
        if action == "diff":
            sub.add_argument("--object-format", choices=("sha1", "sha256"), default="sha1")
            sub.add_argument("--context", type=int, default=3, metavar="LINES")
            sub.add_argument("--glob", default="*", help="Select by basename")
            sub.add_argument("--exclude", default=".git", help="Prune a basename glob")
            sub.add_argument("--max-bytes", type=int, default=8 << 20)
            sub.add_argument("--max-files", type=int, default=4096)
            sub.add_argument("--reverse", action="store_true", help="Show the inverse patch")
        sub.add_argument("--memory", type=int, metavar="MIB")
        sub.add_argument("--cpus", type=int)
        sub.add_argument("--volume")
        if action != "create":
            sub.add_argument("--drive", action="append", help="Match the ordered system data disks")
        sub.add_argument("--workspace")
        sub.add_argument("--kernel")
        sub.add_argument("--docker", action="store_true", default=None)
        if action in ("create", "clone"):
            sub.add_argument("--setup", help="Guest command whose changes will be saved")
            sub.add_argument("--warmup", help="Profile a guest command in a disposable copy")
            sub.add_argument("--no-sync", action="store_true",
                             help="Skip disk sync. A crash may lose this disposable checkpoint")
        if action in ("create", "clone", "run"):
            sub.add_argument("--timeout-ms", type=int, default=10000)
    return parser


def metadata(item):
    return item.describe()


def console(vm, reboots=0):
    """Connect the current terminal to the raw guest UART until Ctrl-] or EOF."""
    if not 0 <= reboots <= 1000:
        raise ValueError("use a reboot limit from 0 to 1000")
    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd) if os.isatty(fd) else None
    if settings:
        print("Guest serial console. Ctrl-] to disconnect.", file=sys.stderr)
        tty.setraw(fd)
    pending = b""
    leave = False
    try:
        while True:
            if not leave and not pending and select.select([fd], [], [], 0)[0]:
                buf = os.read(fd, 4096)
                pending, esc, _ = buf.partition(b"\x1d")
                leave = not buf or bool(esc)
            reply = vm.console(pending, wait_ms=10)
            sys.stdout.buffer.write(reply.data)
            sys.stdout.buffer.flush()
            pending = pending[reply.accepted:]
            if not reply.running and reboots and not leave and vm.info().get("halt_reason") == "reset":
                reboots -= 1
                pending = b""  # Never queue old serial input for the new kernel.
                vm.power_cycle()
                continue
            if not reply.running or (leave and not pending):
                return
    finally:
        if settings:
            termios.tcsetattr(fd, termios.TCSADRAIN, settings)


def system_mcp(args):
    """Replace the trusted launcher. Only the Blood tool server owns stdio."""
    volumes = [args.disk, *args.drive]
    names = volumes + ([] if args.fast else [args.kernel])
    if args.snapshot is not None:
        names.append(args.snapshot)
    if (len(volumes) > 4 or len(set(volumes)) != len(volumes) or
            any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", item) for item in names)):
        raise ValueError("use distinct volume names and valid identifiers")
    default_args = "quiet loglevel=3 systemd.show_status=false"
    memory = args.memory if args.memory is not None else (128 if args.fast else 512)
    env = dict(BLOODBOX_SYSTEM="1", BLOODBOX_SYSTEM_PORT="agent",
               BLOODBOX_BOOT_ARGS=default_args if args.boot_args is None else args.boot_args,
               BLOODBOX_BOOT_CONSOLE=args.console, BLOODBOX_DRIVES=",".join(args.drive),
               BLOODBOX_VOLUME=args.disk, BLOODBOX_BOOT_TIMEOUT_MS=str(args.boot_timeout_ms),
               BLOODBOX_KERNEL="" if args.fast else args.kernel, BLOODBOX_MEMORY_MIB=str(memory),
               BLOODBOX_CPUS=str(args.cpus), BLOODBOX_CLOCK=args.clock)
    if args.disk_mode != "auto":
        env["BLOODBOX_DISK_MODE"] = args.disk_mode
    command = [str(ROOT/"build/bloodbox"), "mcp", "system"]
    if args.snapshot is not None:
        command.append(args.snapshot)
    if args.tools is not None:
        command.extend(["--tools", args.tools])
    os.chdir(ROOT)
    os.execve(command[0], command, env)


def system_command(args):
    if args.action == "mcp":
        return system_mcp(args)
    opts = {"console": args.console}
    if args.action == "exec":
        opts["port"] = "agent"
    if args.boot_args is not None:
        opts["boot_args"] = args.boot_args
    exports = [(0, Volume(args.save_disk))] if args.save_disk else []
    for index, name in args.save_drive:
        if index not in ("1", "2", "3") or int(index) > len(args.drive):
            raise ValueError("use an attached drive index from 1 to 3")
        exports.append((int(index), Volume(name)))
    if len({disk for _, disk in exports}) < len(exports):
        raise ValueError("each exported disk needs a distinct name")
    with System(args.disk, kernel=None if args.fast else args.kernel, cpus=args.cpus,
                drives=args.drive, memory=args.memory, snapshot=args.snapshot, disk_mode=args.disk_mode, clock=args.clock,
                **opts) as vm:
        vm.info()
        status = 0
        if args.action == "console":
            console(vm, args.reboots)
        elif args.action == "exec":
            vm.wait_agent(timeout_ms=args.boot_timeout_ms)
            result = vm.exec_bytes(args.command, timeout_ms=args.timeout_ms)
            if result.get("error"):
                raise RuntimeError(result["error"])
            sys.stdout.buffer.write(result["stdout"])
            sys.stderr.buffer.write(result["stderr"])
            if result.get("stdout_truncated") or result.get("stderr_truncated"):
                print("guest output truncated at the per-stream byte limit", file=sys.stderr)
            status = result["code"]
            if exports:
                vm.checked("exec", cmd="sync", timeout_ms=args.timeout_ms)
        else:
            if not args.snapshot:
                vm.expect(b"bb# ", timeout_ms=args.timeout_ms)
            result = vm.shell(args.command, timeout_ms=args.timeout_ms)
            sys.stdout.write(result["stdout"])
            status = result["code"]
            if args.poweroff:
                halt = vm.wait_halt("poweroff\n", timeout_ms=args.timeout_ms)
                if halt.reason != "poweroff":
                    raise RuntimeError(f"expected a clean poweroff, received {halt.reason}")
            elif exports and not vm.shell("sync", timeout_ms=args.timeout_ms)["ok"]:
                raise RuntimeError("guest sync failed")
        if args.save:
            vm.snapshot(args.save)
        for index, disk in exports:
            vm.save_disk(disk.name, index=index)
        raise SystemExit(status)


def cluster_command(group, node, command, timeout):
    if node not in group.names:
        raise ValueError(f"unknown cluster member {node!r}")
    with group.foreground(node) as vm:
        if vm.system:
            return vm.shell(command, timeout_ms=timeout)
        return vm.exec(command, timeout_ms=timeout, limit=262144)


def manage_cluster(args):
    if args.action == "list":
        return [s.info() for s in ClusterSnapshot.list()]
    item = ClusterSnapshot(args.name)
    if args.action == "create":
        with Cluster(len(args.node)) as group:
            for name, image in args.node:
                group.add(name, image, memory=args.memory, cpus=args.cpus, kernel=args.kernel)
            for name, command in args.setup:
                result = cluster_command(group, name, command, args.timeout_ms)
                if not result["ok"]:
                    raise ValueError(f"setup on {name} failed with status {result['code']}")
            return group.snapshot(args.name).info()
    if args.action == "show":
        return item.info()
    if args.action == "delete":
        item.delete()
        return dict(deleted=item.name)
    with item.branch() as group:
        if args.action == "verify":
            network = group.network()
            for name in group.names:
                vm = group[name]
                if vm.system:
                    vm.console(wait_ms=1)
                else:
                    vm.checked("ping")
            return dict(verified=True, **network)
        result = cluster_command(group, args.node, args.command, args.timeout_ms)
        if args.save and result["ok"]:
            group.snapshot(args.save)
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result.get("error", "") + result.get("stderr", ""))
        if result.get("stdout_truncated") or result.get("stderr_truncated"):
            print("[output truncated]", file=sys.stderr)
        raise SystemExit(result["code"])


def dispatch(args):
    if args.resource == "cluster":
        return manage_cluster(args)
    if args.resource == "system":
        return system_command(args)
    if args.resource == "kernel":
        if args.action == "import":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", args.name) or args.name == "ubuntu":
                raise ValueError("invalid or reserved kernel name")
            if len(args.module) > 32 or not all(p.is_file() for p in (args.path, *args.module)):
                raise ValueError("provide a regular kernel file and at most 32 uncompressed modules")
            with args.path.open("rb") as f:
                h = f.read(640)
            if (len(h) != 640 or h[510:512] != b"\x55\xaa" or h[514:518] != b"HdrS" or
                    int.from_bytes(h[518:520], "little") < 0x20c or not h[566] & 1):
                raise ValueError("requires an x86-64 bzImage implementing Linux boot protocol 2.12+")
            env = os.environ.copy()
            env.pop("BLOODBOX_BOOT_INITRD", None)
            if args.boot_initrd is not None:
                if not args.boot_initrd.is_file() or not 1 <= args.boot_initrd.stat().st_size <= 256 << 20:
                    raise ValueError("use a regular, nonempty boot initramfs of up to 256 MiB")
                env["BLOODBOX_BOOT_INITRD"] = str(args.boot_initrd.resolve())
            result = subprocess.run([ROOT/"scripts/compat-image.sh", args.name, args.path.resolve(),
                                     *(p.resolve() for p in args.module)], cwd=ROOT, env=env)
            if result.returncode:
                raise RuntimeError("could not import kernel")
            return dict(imported=args.name)
        return [dict(name=p.name, bytes=(p/"vmlinuz").stat().st_size,
                     initrd_bytes=(p/"initrd").stat().st_size,
                     boot_initrd_bytes=(p/"boot-initrd").stat().st_size if (p/"boot-initrd").is_file() else 0)
                for p in sorted((ROOT/"build/kernels").glob("*"))
                if re.fullmatch(r"[A-Za-z0-9_-]{1,48}", p.name) and not p.is_symlink()
                and (p/"vmlinuz").is_file() and (p/"initrd").is_file()]
    if args.resource == "tune":
        profile = Profile(args.image, args.memory, args.cpus)
        if args.clear:
            profile.delete()
            return dict(deleted=profile.filename)
        return profile.tune(args.warmup, timeout_ms=args.timeout_ms)
    if args.resource == "images":
        return [dict(name=p.stem, bytes=p.stat().st_size,
                     format="erofs-dax" if p.suffix == ".erofs" else "squashfs")
                for p in sorted((ROOT/"build").iterdir())
                if p.suffix in (".sqfs", ".erofs") and re.fullmatch(r"[A-Za-z0-9_-]{1,48}", p.stem)
                and not p.is_symlink() and p.is_file()]
    if args.resource == "volume":
        if args.action == "list":
            return [metadata(v) for v in Volume.list()]
        if args.action == "create":
            return metadata(Volume.create(args.name, args.size))
        if args.action == "seed":
            from sdk.nocloud import agent_data, read_payload
            if args.vmgenid and not args.agent:
                raise ValueError("--vmgenid needs --agent")
            data = agent_data(args.vmgenid) if args.agent else read_payload(args.user_data)
            return metadata(Volume.nocloud(args.name, user_data=data,
                instance_id=args.instance_id, hostname=args.hostname,
                network_config=read_payload(args.network_config),
                vendor_data=read_payload(args.vendor_data)))
        if args.action == "import":
            load = Volume.import_raw if args.format == "raw" else Volume.import_qcow2
            return metadata(load(args.name, args.path))
        item = Volume(args.name)
        if args.action == "export":
            export = item.export_raw if args.format == "raw" else item.export_qcow2
            return dict(exported=str(export(args.path)))
        if args.action == "show":
            return metadata(item)
        item.delete()
        return dict(deleted=item.name)
    if args.action == "list":
        return [metadata(s) for s in Snapshot.list(args.image)]
    filters = {k: getattr(args, k) for k in ("memory", "cpus", "volume", "workspace", "docker", "kernel")
               if getattr(args, k) is not None}
    if args.action == "create":
        return save(Box(args.image, disk_mode=args.disk_mode, clock=args.clock, **filters), args.name, args)
    if args.drive:
        filters["drives"] = tuple(args.drive)
    matches = [s for s in Snapshot.list(args.image) if s.name == args.name
               and all(getattr(s, k) == v for k, v in filters.items())]
    if not matches:
        raise ValueError("no matching snapshot")
    if len(matches) != 1:
        raise ValueError("ambiguous name, narrow with --memory, --cpus, --volume, --drive, --kernel or --workspace")
    item = matches[0]
    if args.action == "show":
        return metadata(item)
    if args.action == "delete":
        item.delete()
        return dict(deleted=item.name)
    if args.action == "clone":
        return save(item.branch(disk_mode=args.disk_mode, clock=args.clock), args.destination, args)
    with item.branch(disk_mode=args.disk_mode, clock=args.clock) as vm:
        if args.action == "diff":
            if item.system:
                raise ValueError("the diff command requires a workspace agent")
            changes = vm.export_changes(glob=args.glob, exclude=args.exclude,
                                        max_bytes=args.max_bytes, max_files=args.max_files)
            if args.reverse:
                changes = changes.reverse()
            patch = changes.diff(context=args.context, object_format=args.object_format)
            sys.stdout.buffer.write(patch.encode())
            raise SystemExit(0)
        if args.action == "verify":
            info = vm.info()
            if info["state"] == "terminal":
                raise ValueError("live terminal checkpoint, use serve to resume it")
            if item.system:
                if info["state"] == "ready":
                    vm.console(wait_ms=1)
            else:
                vm.checked("ping")
            return dict(verified=True, **info)
        if item.system:
            result = vm.shell(args.command, timeout_ms=args.timeout_ms)
            sys.stdout.write(result["stdout"])
            raise SystemExit(result["code"])
        result = vm.exec(args.command, timeout_ms=args.timeout_ms, limit=262144)
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result.get("error", "") + result["stderr"])
        if result["stdout_truncated"] or result["stderr_truncated"]:
            print("[output truncated]", file=sys.stderr)
        raise SystemExit(result["code"])


def save(vm, name, args):
    with vm:
        if args.setup is not None:
            if vm.system:
                result = vm.shell(args.setup, timeout_ms=args.timeout_ms)
                if not result["ok"]:
                    raise ValueError(f"serial setup failed with status {result['code']}")
            else:
                vm.checked("exec", cmd=args.setup, timeout_ms=args.timeout_ms)
        result = vm.snapshot(name, warmup=args.warmup, timeout_ms=args.timeout_ms,
                             durable=not args.no_sync)
        snap = next(s for s in vm.snapshots() if s.name == name)
        return dict(**metadata(snap), elapsed_us=result["elapsed_us"], reflink=result["reflink"],
                    durable=result["durable"])


if __name__ == "__main__":
    try:
        print(json.dumps(dispatch(configure().parse_args()), ensure_ascii=False))
    except (ValueError, OSError, RuntimeError, EOFError, BufferError) as exc:
        print(f"bloodbox: {exc}", file=sys.stderr)
        sys.exit(1)
