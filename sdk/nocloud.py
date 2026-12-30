"""Build a local cloud-init NoCloud data source from operator input only."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import subprocess
import uuid

LIMIT = 2 << 20


def agent_data(vmgenid=None):
    """Generate an offline guest installation. Embed only the requested files."""
    root = Path(__file__).resolve().parents[1]
    def encode(path):
        with Path(path).open("rb") as f:
            blob = f.read((1 << 20) + 1)
        if not blob or len(blob) > 1 << 20:
            raise ValueError("use a nonempty guest binary or module up to 1 MiB")
        return base64.encodebytes(blob).decode("ascii")
    extra = ""
    if vmgenid is not None:
        extra = f"""install -d -m 755 /usr/local/lib
base64 -d >/usr/local/lib/bloodbox-vmgenid.ko <<'DRIVER'
{encode(vmgenid)}DRIVER
cat >/etc/systemd/system/bloodbox-generation.service <<'UNIT'
[Unit]
Description=Load the guest VM generation driver
Before=bloodbox-agent.service
ConditionKernelCommandLine=bloodbox.agent=1
ConditionPathExists=!/sys/bus/acpi/drivers/vmgenid/BBX0001:00
ConditionPathExists=!/sys/bus/platform/drivers/vmgenid/BBX0001:00

[Service]
Type=oneshot
ExecStart=/sbin/insmod /usr/local/lib/bloodbox-vmgenid.ko
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now bloodbox-generation.service
"""
    unit = (root/"scripts/bloodbox-agent.service").read_text()
    return f"""#!/bin/sh
set -eu
groupadd --gid 55000 bb-agent
useradd -N -u 55000 -g 55000 -d /workspace -M -s /bin/false -p '!' -l bb-agent
install -d -m 755 /usr/libexec
base64 -d >/usr/libexec/bloodbox-agent <<'AGENT'
{encode(root/"build/bloodbox-agent")}AGENT
chmod 755 /usr/libexec/bloodbox-agent
cat >/etc/systemd/system/bloodbox-agent.service <<'UNIT'
{unit}
UNIT
{extra}systemctl daemon-reload
systemctl enable --now bloodbox-agent.service
"""


def _payload(value, field):
    if isinstance(value, str):
        value = value.encode("utf-8")
    if not isinstance(value, bytes) or len(value) > LIMIT:
        raise ValueError(f"{field} must be bytes or text of at most 2 MiB")
    return value


def read_payload(path):
    if path is not None:
        with Path(path).open("rb") as f:
            return _payload(f.read(LIMIT + 1), str(path))


def build_seed(directory, *, user_data, instance_id, hostname, network_config, vendor_data):
    if instance_id is None:
        instance_id = "iid-bb-" + uuid.uuid4().hex
    if not isinstance(instance_id, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", instance_id):
        raise ValueError("use a 1–128 character NoCloud instance ID")
    meta = {"instance-id": instance_id}
    if hostname is not None:
        label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
        if (not isinstance(hostname, str) or len(hostname) > 253 or
                not all(re.fullmatch(label, part) for part in hostname.split("."))):
            raise ValueError("invalid NoCloud local hostname")
        meta["local-hostname"] = hostname
    files = {"meta-data": json.dumps(meta) + "\n", "user-data": user_data}
    for name, value in (("network-config", network_config), ("vendor-data", vendor_data)):
        if value is not None:
            files[name] = value
    for name, value in files.items():
        (directory / name).write_bytes(_payload(value, name))

    seed = directory / "seed.iso"
    subprocess.run(["genisoimage", "-quiet", "-output", seed, "-volid", "cidata",
                    "-joliet", "-rock", *files], cwd=directory, check=True,
                   stdin=subprocess.DEVNULL)
    # Block device slots use whole MiB, with a minimum size of 32 MiB.
    with seed.open("r+b") as f:
        f.truncate(32 << 20)
    return seed
