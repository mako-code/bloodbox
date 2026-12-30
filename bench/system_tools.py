#!/usr/bin/env python3
"""Exercise unprivileged process, file and snapshot tools under a distribution init."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import time
from uuid import UUID, uuid4

from measure import Run, ROOT, guest, pss, require, timed
from cloud import BOOT, NETWORK
from bloodbox import System, Volume


IMAGES = ("alpine", "ubuntu", "debian13-cloud", "ubuntu2404-cloud")
PROBE = """set -eu
id -u; id -g; id -G; id -un; pwd; cat /proc/1/comm; nproc
grep -E '^(Cap|NoNewPrivs)' /proc/self/status
cat /proc/self/cgroup
test ! -w /etc/passwd
test ! -r /root
test -e /sys/bus/acpi/drivers/vmgenid/BBX0001:00 ||
  test -e /sys/bus/platform/drivers/vmgenid/BBX0001:00
cat /proc/sys/kernel/random/boot_id
uname -r"""
DATABASE = """import sqlite3
db = sqlite3.connect("agent.db", isolation_level=None)
assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
db.execute("PRAGMA synchronous=FULL")
db.execute("CREATE TABLE edits(value TEXT)")
db.execute("INSERT INTO edits VALUES('base')")
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO edits VALUES('draft')")
def state():
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    print(db.in_transaction, *[r[0] for r in db.execute("SELECT value FROM edits ORDER BY rowid")])
state()"""


def name():
    return "svc-" + uuid4().hex


def usec(start):
    return (time.perf_counter_ns() - start) / 1000


def driver(kernel):
    return "kernels/ubuntu2404-cloud/vmgenid.ko" if kernel == "ubuntu2404-cloud" else None


def root(image):
    return "systems/" + image + (".raw" if image.endswith("-cloud") else ".ext4")


def identity(vm, image, cpus):
    lines = guest(vm, PROBE).splitlines()
    require(len(lines) == 16 and lines[:7] == ["55000", "55000", "55000", "bb-agent",
            "/workspace", "init" if image == "alpine" else "systemd", str(cpus)], lines)
    require([int(l.split()[1], 16) for l in lines[7:12]] == [0]*5, lines)
    require(lines[12].split() == ["NoNewPrivs:", "1"] and
            lines[13].endswith("/bloodbox/bb-tools"), lines)
    if image.endswith("-cloud"):
        # --wait emits a stream of progress dots on some cloud-init versions.
        # Require a successful wait, then query the final state precisely.
        status = guest(vm, "cloud-init status --wait >/dev/null && cloud-init status && "
                       "systemctl is-active dbus bloodbox-agent.service",
                       timeout_ms=90000)
        require(status.splitlines() == ["status: done", "active", "active"], status)
    elif image == "ubuntu":
        require(guest(vm, "systemctl is-active bloodbox-agent.service") == "active\n", "agent unit")
    return str(UUID(lines[14])), lines[15]


def ready(vm, cloud):
    # There is no password, key or operator shell on the cloud disks.
    logs = b"" if cloud else vm.expect(b"bb# ", timeout_ms=90000)
    logs += vm.wait_agent(timeout_ms=300000, poll_ms=25)
    for msg in (b"soft lockup", b"Kernel panic", b"I/O error", b"EXT4-fs error"):
        require(msg not in logs, logs[-1000:])
    info = vm.info()
    require(info["port_connected"] and info["serial_port"] == "agent", info)
    return len(logs)


def cell(vm, source, answer):
    result = vm.python(source, timeout_ms=30000)
    require(result["ok"] and result["stdout"] == answer + "\n" and not result["stderr"], result)


def checkpoint_work(vm, cloud):
    # Leave buffered output in the pipe, the reader alive, and the database
    # write lock held. All must survive an independent process reopening it.
    vm.write("revision", "base")
    if cloud:
        cell(vm, DATABASE, "True base draft")
    proc = vm.popen("printf 'one\\ntwo\\n'; cat; printf 'done\\n' >&2")
    first = proc.io(readline=True, wait_ms=5000)
    require(first.stdout == b"one\n" and first.running, first)
    expired = vm.exec("sleep 25 & wait", timeout_ms=100)
    require(expired["timed_out"] and expired["code"] == 124, expired)
    require(vm.processes()[0]["process"] == proc.id, "pipe disappeared on timeout")
    return proc.id


def consume(vm, proc, cloud, token):
    require(vm.read("revision") == "base", "file state leaked")
    vm.write("revision", token)
    with vm.attach_process(proc) as child:
        data = token.encode() * 8193
        out = child.communicate(data, timeout_ms=30000)
        require(out.accepted == len(data) and out.done and out.code == 0 and
                out.stdout == b"two\n" + data and out.stderr == b"done\n", "restored pipe mismatch")
    require(not vm.processes(), "process handle leak")
    if cloud:
        cell(vm, "state()", "True base draft")
        # A separate connection must still see only committed rows.
        require(guest(vm, """python3 -c 'import sqlite3; print(*sqlite3.connect("agent.db").execute(
            "select value from edits").fetchone())'""") == "base\n", "uncommitted row leaked")
        cell(vm, f"""db.execute("INSERT INTO edits VALUES(?)", ({token!r},))
db.execute("COMMIT")
state()""", "False base draft " + token)
    require(vm.read("revision") == token, "file mutation lost")


def sample(report, image, cpus, args):
    cloud = image.endswith("-cloud")
    kernel = None if image == "alpine" else image
    memory = 1024 if cloud else 768 if kernel else 256
    genids, randoms = set(), set()
    opts = dict(image=image, cpus=cpus, memory=memory, console=args.console)
    print("System tools", opts, flush=True)

    def unique(machine):
        info = machine.info()
        gid = UUID(info["generation_id"])
        nonce = UUID(guest(machine, "cat /proc/sys/kernel/random/uuid").strip())
        require(gid not in genids and nonce not in randoms and not info["console_dropped_bytes"],
                "duplicate generation or lost console output")
        genids.add(gid)
        randoms.add(nonce)

    with ExitStack() as stack:
        def own(item):
            stack.callback(item.delete)
            return item
        setup = time.perf_counter_ns()
        disk = own(Volume.import_raw(name(), ROOT/"build"/root(image)))
        config = {}
        if cloud:
            module = driver(kernel)
            seed = own(Volume.agent_seed(name(), hostname="bb-cloud", network_config=NETWORK,
                        vmgenid=ROOT/"build"/module if module else None))
            config.update(drives=[seed], boot_args=BOOT)
        prepare = usec(setup)
        start = time.perf_counter_ns()
        with System(disk, cpus=cpus, memory=memory, kernel=kernel, console=args.console,
                    port="agent", **config) as vm:
            log_bytes = ready(vm, cloud)
            first = usec(start)
            boot = identity(vm, image, cpus)
            verified = usec(start)
            unique(vm)
            report.record("system-agent-boot", [dict(prepare_us=prepare, ready_us=first,
                          verified_us=verified, pss_kib=pss(vm), serial_bytes=log_bytes,
                          boot_id=boot[0], release=boot[1])], **opts)
            samples = []
            for i in range(args.calls):
                command = f"printf '%s' {i}"
                fresh, result = timed(guest, vm, command)
                require(result == str(i), result)
                burst, group = timed(vm.exec_many, [command]*5, atomic=False)
                require(group["ok"] and [r["stdout"] for r in group["results"]] == [str(i)]*5, group)
                samples.append(dict(exec_us=fresh, five_us=burst))
            report.record("system-tools", samples, **opts)
            blob = bytes(range(256)) * (args.mib*4096) + b"\x00\x0f\xff"
            sent, _ = timed(vm.put, "blob", blob)
            got, data = timed(vm.get, "blob")
            require(data == blob and guest(vm, "sha256sum blob").split()[0] == sha256(blob).hexdigest(),
                    "file mismatch")
            report.record("system-file", [dict(put_us=sent, get_us=got, sha256=sha256(blob).hexdigest())],
                          bytes=len(blob), **opts)
            proc = checkpoint_work(vm, cloud)
            mark, _ = timed(vm.mark)
            rewinds = []
            for i in range(args.rounds):
                consume(vm, proc, cloud, "try-" + str(i))
                start = time.perf_counter_ns()
                vm.rewind()
                require(vm.read("revision") == "base", "rewind failed")
                rewinds.append(dict(rewind_to_read_us=usec(start), pss_kib=pss(vm)))
                unique(vm)
            vm.unmark()
            require(identity(vm, image, cpus) == boot, "guest changed after rewind")
            report.record("system-rewind", rewinds, mark_us=mark, **opts)
            templates = []
            capture, seed = timed(vm.template, storage="file")
            with seed:
                for i in range(args.rounds):
                    start = time.perf_counter_ns()
                    with seed.branch() as branch:
                        require(branch.read("revision") == "base", "template state lost")
                        templates.append(dict(branch_to_read_us=usec(start), pss_kib=pss(branch)))
                        unique(branch)
                        consume(branch, proc, cloud, "fork-" + str(i))
            report.record("system-template", templates, capture_us=capture, **opts)
            tag = name()
            save, _ = timed(vm.snapshot, tag)
            snapshot = own(next(s for s in vm.snapshots() if s.name == tag))
            consume(vm, proc, cloud, "parent")
        # A separate VMM must be able to resume the live snapshot after
        # the parent and all of its descriptors are gone.
        start = time.perf_counter_ns()
        with snapshot.branch() as restored:
            require(restored.read("revision") == "base", "named state lost")
            restore = usec(start)
            unique(restored)
            consume(restored, proc, cloud, "named")
            require(identity(restored, image, cpus) == boot, "guest changed after named restore")
            require(restored.get("blob") == blob, "snapshot file mismatch")
            guest(restored, "sync", timeout_ms=60000)
            if not cloud:
                require(restored.wait_halt("poweroff\n", timeout_ms=60000).reason == "poweroff",
                        "unclean operator shutdown")
            start = time.perf_counter_ns()
            restored.power_cycle(force=cloud)
            ready(restored, cloud)
            reboot = identity(restored, image, cpus)
            cycle = usec(start)
            unique(restored)
            require(reboot[0] != boot[0] and reboot[1] == boot[1], reboot)
            require(restored.read("revision") == "named" and restored.get("blob") == blob,
                    "reboot lost synced files")
            if cloud:
                cell(restored, """import sqlite3
db = sqlite3.connect("agent.db")
assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
print(*[row[0] for row in db.execute("SELECT value FROM edits ORDER BY rowid")])""",
                     "base draft named")
            report.record("system-snapshot", [dict(save_us=save, restore_to_read_us=restore,
                          power_cycle_to_verified_us=cycle, distinct_generations=len(genids),
                          forced_after_sync=cloud, sqlite_wal=cloud, reboot_id=reboot[0])], **opts)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--images", nargs="+", choices=IMAGES, default=IMAGES[:2])
    cli.add_argument("--cpus", nargs="+", type=int, default=[1, 4], choices=range(1, 33))
    cli.add_argument("--console", default="hvc0", choices=("hvc0", "ttyS0"))
    cli.add_argument("--calls", type=int, default=32)
    cli.add_argument("--rounds", type=int, default=4)
    cli.add_argument("--mib", type=int, default=2)
    cli.add_argument("--output", default="bench/results/system-tools.json")
    args = cli.parse_args()
    if min(args.rounds, args.calls, args.mib) < 1 or args.mib > 63:
        cli.error("use positive counts and transfer 1-63 MiB")
    files = ["bloodbox-agent", "../scripts/bloodbox-agent.service", "../bloodbox.py",
             "../bench/system_tools.py", "../bench/cloud.py", "../sdk/serial.py",
             "../sdk/storage.py", "../sdk/nocloud.py", "../sdk/processes.py"]
    for image in args.images:
        files.append(root(image))
        if image == "alpine":
            files.append("vmlinux-system")
        else:
            base = "kernels/" + image + "/"
            files += [base + "vmlinuz", base + ("boot-initrd" if image.endswith("-cloud") else "initrd")]
            if driver(image):
                files.append(driver(image))
    report = Run(args.output, files, __doc__)
    for image in args.images:
        for cpus in args.cpus:
            sample(report, image, cpus, args)
    report.finish()


if __name__ == "__main__":
    main()
