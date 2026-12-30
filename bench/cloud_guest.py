"""Guest-only NoCloud fixture. The serial port accepts a fixed test protocol."""
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import time
import traceback


def command(*args):
    return subprocess.check_output(args, text=True, timeout=180).strip()


def output(**fields):
    print("\nBBX-RESULT " + json.dumps(fields, separators=(",", ":"), ensure_ascii=True) + "\nBBX-ACK", flush=True)


def report(db, event):
    rows = {}
    for key, body in db.execute("SELECT id, data FROM branches ORDER BY id"):
        rows[key] = hashlib.sha256(body).hexdigest()
    output(event=event, rows=rows, transaction=db.in_transaction,
           integrity=db.execute("PRAGMA quick_check").fetchone()[0],
           boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
           nonce=Path("/proc/sys/kernel/random/uuid").read_text().strip())


def main():
    if Path("/proc/1/comm").read_text().strip() != "systemd" or not Path("/dev/vda1").exists():
        raise RuntimeError("expected the cloud guest")
    # systemd starts this service with a dedicated serial port and no getty.
    tty = os.ttyname(sys.stdin.fileno())
    if tty not in ("/dev/ttyS0", "/dev/hvc0"):
        raise RuntimeError("expected a dedicated guest console")
    command("stty", "-F", tty, "-echo")
    status = command("cloud-init", "status", "--wait")
    # 6.8 binds an ACPI driver, 6.12 and later use the platform bus.
    def driver():
        return next((bus for bus in ("acpi", "platform") if
                     Path(f"/sys/bus/{bus}/drivers/vmgenid/BBX0001:00").exists()), None)
    if not driver() and Path("/usr/local/lib/bloodbox-vmgenid.ko").exists():
        command("insmod", "/usr/local/lib/bloodbox-vmgenid.ko")
    elif not driver():
        command("modprobe", "vmgenid")
    db = sqlite3.connect("/var/lib/bloodbox-cloud-test.db", isolation_level=None)
    mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA cache_size=-512")
    db.execute("CREATE TABLE IF NOT EXISTS branches(id TEXT PRIMARY KEY, data BLOB)")
    db.execute("INSERT OR IGNORE INTO branches VALUES('base', ?)", (b"base",))
    osinfo = platform.freedesktop_os_release()
    output(event="ready", mode=mode, seed=command("cloud-id"), state=status,
           generation_driver=driver(), dbus=command("systemctl", "is-active", "dbus"),
           failed=command("systemctl", "--failed", "--no-legend", "--plain"),
           hostname=platform.node(), kernel=platform.release(), cpus=int(command("nproc")),
           root=command("findmnt", "-rn", "-o", "SOURCE,FSTYPE", "/"),
           os=osinfo["ID"], version=osinfo["VERSION_ID"],
           boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    while True:
        action = sys.stdin.readline(128).strip()
        if action in ("reboot", "poweroff"):
            db.close()
            command("systemctl", "--no-block", action)
            return
        if action in ("root", "branch", "child"):
            db.execute("BEGIN IMMEDIATE")
            block = hashlib.sha256(action.encode()).digest() * (1 << 17)
            db.execute("INSERT INTO branches VALUES(?, ?)", (action, block))
        elif action == "commit":
            db.commit()
        elif action == "rollback":
            db.rollback()
        elif action == "fork":
            for _ in range(100):
                # Consume the marker before taking any next checkpoint, so
                # a later branch cannot pass on a prior clone's event.
                if "crng reseeded due to virtual machine fork" in command("dmesg", "--read-clear"):
                    break
                time.sleep(0.02)
            else:
                raise RuntimeError("guest generation interrupt was not observed")
        elif action != "read":
            raise ValueError("unrecognized test verb")
        report(db, action)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        traceback.print_exc()
        output(event="error", error=str(exc)[:256])
        raise
