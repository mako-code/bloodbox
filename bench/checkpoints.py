"""Checked VM-state save and restore for the KVM baselines.

Each measurement destroys the original VMM, starts a new process and checks
the first guest shell response. The boot ID and a tmpfs file must survive.
"""
import contextlib
import http.client
import json
import os
import socket
import subprocess
import time

READY = "printf ready"
IDENTITY = "cat /proc/sys/kernel/random/boot_id; cat /tmp/snapshot-token"


def elapsed(start):
    return (time.perf_counter_ns() - start) / 1000


def connect(vm, path):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(15)
            sock.connect(str(vm.dir / path))
            return sock
        except (FileNotFoundError, ConnectionRefusedError):
            sock.close()
            if vm.process.poll() is not None:
                raise RuntimeError(f"VMM exited before {path} was ready") from None
            time.sleep(.00025)
    raise TimeoutError(path)


def request(vm, method, path, body=None):
    with contextlib.closing(http.client.HTTPConnection("localhost", timeout=15)) as conn:
        conn.sock = connect(vm, "api.sock")
        conn.request(method, path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        data = response.read()
        if response.status >= 300:
            raise RuntimeError((path, response.status, data))
        return data


@contextlib.contextmanager
def qmp(vm):
    with connect(vm, "qmp.sock") as sock, sock.makefile("rb") as stream:
        if "QMP" not in json.loads(stream.readline()):
            raise RuntimeError("no QMP hello")

        def command(verb, **args):
            sock.sendall(json.dumps({"execute": verb, "arguments": args}).encode() + b"\n")
            while True:
                result = json.loads(stream.readline())
                if "event" in result:
                    continue
                if "error" in result:
                    raise RuntimeError((verb, result))
                return result["return"]

        command("qmp_capabilities")
        yield command


def configure(vm, tool):
    if tool == "firecracker":
        path = vm.dir / "vm.json"
        config = json.loads(path.read_text())
        config["boot-source"]["boot_args"] += " bench_snapshot=1"
        path.write_text(json.dumps(config))
        vm.command.remove("--no-api")
        vm.command.extend(["--api-sock", "api.sock"])
    elif tool == "cloud-hypervisor":
        vm.command[vm.command.index("--cmdline") + 1] += " bench_snapshot=1"
        vm.command.extend(["--api-socket", "api.sock"])
        (vm.dir / "snapshot").mkdir()
    elif tool == "qemu":
        vm.command.extend(["-qmp", "unix:qmp.sock,server=on,wait=off"])
    else:
        raise ValueError(tool)


def migrate(command):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = command("query-migrate")
        if result.get("status") == "completed":
            return
        if result.get("status") in ("failed", "cancelled"):
            raise RuntimeError(result)
        time.sleep(.00025)
    raise TimeoutError("QEMU migration")


def save(vm, tool):
    if tool == "firecracker":
        request(vm, "PATCH", "/vm", {"state": "Paused"})
        request(vm, "PUT", "/snapshot/create",
                dict(snapshot_type="Full", snapshot_path="state", mem_file_path="ram"))
    elif tool == "cloud-hypervisor":
        request(vm, "PUT", "/api/v1/vm.pause")
        request(vm, "PUT", "/api/v1/vm.snapshot",
                dict(destination_url=(vm.dir / "snapshot").as_uri()))
    else:
        with qmp(vm) as command:
            command("stop")
            command("migrate", uri="file:snapshot")
            migrate(command)


def ensure_synced(vm, tool):
    """Include explicit file and directory flushes as a separate measurement."""
    paths = [vm.dir / "snapshot"]
    dirs = [vm.dir]
    if tool == "firecracker":
        paths = [vm.dir / "state", vm.dir / "ram"]
    elif tool == "cloud-hypervisor":
        root = paths[0]
        paths = [p for p in root.rglob("*") if p.is_file()]
        dirs = [*sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True), root, *dirs]
    if not paths:
        raise RuntimeError("no checkpoint artifacts")
    for path in paths:
        with path.open("rb") as f:
            os.fsync(f.fileno())
    for directory in dirs:
        fd = os.open(directory, os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return sum(p.stat().st_blocks for p in paths) / 2


def restore(vm, tool):
    if tool == "firecracker":
        args = [vm.command[0], "--api-sock", "api.sock"]
    elif tool == "cloud-hypervisor":
        url = (vm.dir / "snapshot").as_uri()
        args = [vm.command[0], "--restore",
                f"source_url={url},memory_restore_mode=copyonwrite,resume=true"]
    else:
        args = [*vm.command, "-incoming", "defer"]
    with vm.log.open("ab") as log:
        vm.process = subprocess.Popen(args, cwd=vm.dir, stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    if tool == "qemu":
        vm.listener.settimeout(15)
        vm.stream, _ = vm.listener.accept()
        vm.stream.settimeout(15)
        with qmp(vm) as command:
            command("migrate-incoming", uri="file:snapshot")
            migrate(command)
            if not command("query-status")["running"]:
                command("cont")
        return
    if tool == "firecracker":
        request(vm, "PUT", "/snapshot/load", dict(snapshot_path="state", resume_vm=True,
                mem_backend=dict(backend_type="File", backend_path="ram")))
    vm.stream = connect(vm, "v.sock")
    vm.stream.sendall(b"CONNECT 5001\n")
    greeting = b""
    while len(greeting) < 64 and not greeting.endswith(b"\n"):
        greeting += vm.receive(1)
    if not greeting.startswith(b"OK "):
        raise RuntimeError(("vsock handshake", greeting))


def benchmark(vm, tool):
    configure(vm, tool)
    vm.boot()
    vm.check(b"x", "printf persisted >/tmp/snapshot-token", b"")
    token = vm.execute(IDENTITY)
    if len(token) != 46 or not token.endswith("\npersisted"):
        raise RuntimeError(f"unexpected identity {token!r}")
    start = time.perf_counter_ns()
    if tool != "qemu":
        vm.stream.close()
    save(vm, tool)
    snapshot_us = elapsed(start)
    allocated = ensure_synced(vm, tool)
    synced_us = elapsed(start)
    vm.process.kill()
    vm.process.wait(timeout=10)
    vm.stream.close()
    vm.stream = None
    for name in ("api.sock", "v.sock", "qmp.sock"):
        (vm.dir / name).unlink(missing_ok=True)
    start = time.perf_counter_ns()
    restore(vm, tool)
    vm.check(b"x", READY, b"ready")
    restore_us = elapsed(start)
    if vm.execute(IDENTITY) != token:
        raise RuntimeError("VM state was lost")
    return snapshot_us, restore_us, synced_us, allocated
