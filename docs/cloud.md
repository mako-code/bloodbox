# Cloud disks on Linux

<!-- toc -->
- [Two pinned images](#two-pinned-images)
- [First boot with NoCloud](#first-boot-with-nocloud)
- [Install the guest service](#install-the-guest-service)
- [Clone a running system](#clone-a-running-system)
- [Disk exchange](#disk-exchange)
<!-- /toc -->

A `System` can boot Debian or Ubuntu with the distribution's own kernel, initramfs, partition table, systemd and cloud-init. There is no host mount of the root disk. The guest sees private write layers on Virtio MMIO block devices. It has a serial port, ACPI shutdown, a VM generation ID and only loopback networking by default.

## Two pinned images

On a Linux KVM host with the [build dependencies](installation.md#optional-features), install `genisoimage` for NoCloud seeds. The optional independent disk format tests use `qemu-img` from `qemu-utils`. Neither tool runs a VM.

```sh
sudo apt-get install -y genisoimage qemu-utils
make cloud-images
```

The [builder](../scripts/cloud_images.py) verifies the archive, expanded disk, kernel and initramfs. To extract the two boot files it attaches the partitioned disk as a secondary device in a temporary VM with a prepared Ubuntu root. The reader mounts ext4 read-only with journal replay disabled. After the first download, `python3 scripts/cloud_images.py --offline` requires local files and checks them again.

| Distribution | Root disk | Kernel profile | Root | Separate boot partition |
| --- | --- | --- | --- | --- |
| [Debian 13 genericcloud](https://cloud.debian.org/images/cloud/trixie/20261217-2695/) | `build/systems/debian13-cloud.raw` | `debian13-cloud` | `/dev/vda1` | None |
| [Ubuntu 24.04 LTS Server](https://cloud-images.ubuntu.com/noble/20261215/) | `build/systems/ubuntu2404-cloud.raw` | `ubuntu2404-cloud` | `/dev/vda1` | `/dev/vda16` |

These images boot Linux directly. The guest's own EFI loader, firmware configuration and boot menu are bypassed. After updating a kernel inside the guest, import the matching host profile before a new cold boot. A named full-system checkpoint records the original kernel command line for future power cycles. Older checkpoints rely on the restoring controller to supply the boot arguments.

## First boot with NoCloud

The example provisions a fresh Debian VM with no external network. The script runs as root under cloud-init. Only supply trusted user data. It prints a marker on the VM's serial port and requests a clean shutdown. Use a private working directory and choose fresh volume names.

```python
from contextlib import ExitStack
from uuid import uuid4
from bloodbox import ROOT, System, Volume

tag = uuid4().hex
setup = """#!/bin/sh
set -eu
. /etc/os-release
printf 'CLOUD-READY %s %s\\n' "$ID" "$VERSION_ID" >/dev/ttyS0
systemctl --no-block poweroff
"""
with ExitStack() as cleanup:
    root = Volume.import_raw("os-" + tag, ROOT/"build/systems/debian13-cloud.raw")
    cleanup.callback(root.delete)
    seed = Volume.nocloud("seed-" + tag, user_data=setup, hostname="bb-cloud",
                          network_config="version: 2\nethernets: {}\n")
    cleanup.callback(seed.delete)
    args = ("root=/dev/vda1 rootfstype=ext4 ds=nocloud quiet "
            "systemd.mask=systemd-networkd-wait-online.service")
    with System(root, kernel="debian13-cloud", drives=[seed], cpus=2, memory=1024,
                boot_args=args) as vm:
        stop = vm.wait_halt(timeout_ms=300000)
        assert stop.reason == "poweroff" and b"CLOUD-READY debian 13" in stop.data
        disk = vm.save_disk("after-" + tag)
        cleanup.callback(disk.delete)
        disk.export_qcow2(ROOT/"build"/("after-" + tag + ".qcow2"))
```

To use Ubuntu, select `ubuntu2404-cloud` for both paths and check for `CLOUD-READY ubuntu 24.04`. The offline example masks the network wait service because the VM has no uplink. Configure networking explicitly when using a private link. First boot includes cloud provisioning, host key generation and distribution services such as Snap. A prepared cloud VM can be checkpointed to avoid paying those costs on every branch.

`Volume.nocloud` writes a private ISO labeled `cidata`. The [NoCloud data source](https://docs.cloud-init.io/en/26.1/reference/datasources/nocloud.html) accepts `user-data`, `meta-data` and optional `network-config` and `vendor-data`. Pass bytes or UTF-8 text up to 2 MiB per payload. The instance ID defaults to a new value per seed. Reusing the same seed across reboots preserves the ID and cloud-init can skip once-per-instance steps. Treat the seed, root, logs, templates and checkpoints as sensitive. Forking keeps the filesystem, application state, SSH identity and cloud instance ID. Guest kernel random reseeding alone does not rotate them.

Cloud images normally have a login prompt. `system run` and `vm.shell` require the trusted development fixture's already-open shell. Use `console`, `expect` or an explicit application protocol for other guests. The [cloud test](../bench/cloud.py) uses a dedicated service that accepts a fixed set of SQLite operations. It installs no general-purpose shell.

## Install the guest service

Use `Volume.agent_seed` to prepare a private NoCloud drive for [ordinary agent calls](systems.md#run-commands) under systemd. The guest runs a setup script as root on **first boot**. It creates a locked `bb-agent` account, installs the static binary and enables the service. Start it with `port="agent"`. An existing account, UID or GID 55000 can prevent installation. A previously initialized cloud volume may skip the setup script. Start from the original disk with a fresh seed and a unique instance ID.

```python
from contextlib import ExitStack
from uuid import uuid4
from bloodbox import ROOT, System, Volume

profile = "debian13-cloud"
tag = uuid4().hex
module = None
if profile == "ubuntu2404-cloud":
    module = ROOT / "build" / "kernels" / profile / "vmgenid.ko"
args = ("root=/dev/vda1 rootfstype=ext4 ds=nocloud quiet loglevel=3 "
        "systemd.show_status=false systemd.mask=systemd-networkd-wait-online.service")
with ExitStack() as cleanup:
    root = Volume.import_raw("disk-" + tag, ROOT/"build"/"systems"/(profile + ".raw"))
    cleanup.callback(root.delete)
    seed = Volume.agent_seed("seed-" + tag, hostname="bb-cloud", vmgenid=module,
                             network_config="version: 2\nethernets: {}\n")
    cleanup.callback(seed.delete)
    with System(root, kernel=profile, drives=[seed], cpus=4, memory=1024,
                port="agent", console="hvc0", boot_args=args) as vm:
        vm.wait_agent(timeout_ms=300000)
        assert vm.exec("cloud-init status --wait", timeout_ms=90000)["ok"]
        assert vm.exec("id -un")["stdout"] == "bb-agent\n"
        assert vm.python("n = 41")["ok"]
        with vm.template(storage="file") as ready, ready.branch() as branch:
            assert branch.python("print(n + 1)")["stdout"] == "42\n"
```

The CLI equivalent is `./bloodbox volume seed NAME --agent --network-config PATH`. On Ubuntu add `--vmgenid build/kernels/ubuntu2404-cloud/vmgenid.ko`. Use only a trusted module for this exact kernel. Attach that seed with `./bloodbox system exec DISK 'id' --drive NAME --kernel PROFILE --memory 1024 --boot-args "$args" --boot-timeout-ms 300000` using the Linux arguments above. Save a live machine with `--save`, or publish a disk with `--save-disk`. The latter runs `sync` while the OS remains live. It can require journal recovery. A one-shot session discards its private disk unless you explicitly save it.

## Clone a running system

Before using a live checkpoint, check the guest's VM generation ID driver. The selected Debian kernel includes the driver. Ubuntu's minimal cloud disk omits the matching module. The [builder](../scripts/cloud_images.py) verifies the package digest pinned from the signed Ubuntu archive, extracts the driver and verifies its decompressed bytes. The [test seed](../bench/cloud.py) copies that module into the guest. The [test service](../bench/cloud_guest.py) loads it on each boot before any state is cloned. The one-shot poweroff example above does not install it.

For your own Ubuntu image install the matching `linux-modules-extra` package or provision the matching driver and load it on every boot. After any kernel change verify the new driver. The tests check both the new host generation ID and a guest kernel reseed notification. They also check independent random UUIDs and the expected Linux boot ID. A reboot must change the boot ID. A live clone retains it. Plan application identity and credential rotation separately.

The default COM1 console carries a login prompt on an ordinary image. Select `console="hvc0"` for a [Virtio console](systems.md#use-the-console) and point the guest service at `/dev/hvc0`. The kernel can use a local virtual terminal while it loads the Virtio MMIO driver from its initramfs. The [two template modes](forks.md#templates) preserve pending device I/O along with CPU state, RAM and private disks.

## Disk exchange

```sh
./bloodbox volume import source /path/to/standalone.qcow2 --format qcow2
./bloodbox volume export source /path/to/new.raw
./bloodbox volume export source /path/to/new.qcow2 --format qcow2
./bloodbox volume seed config --user-data ./user-data --hostname bb-cloud \
    --instance-id iid-demo --network-config ./network-config
```

`Volume.import_qcow2(name, path)` and `disk.export_qcow2(path)` are the Python equivalents. Raw remains the CLI default. Both formats require a closed, trusted, regular file and a virtual size of 32 to 131072 whole MiB. Publication never replaces a destination. The importer takes the active sector view only. It does not import RAM, past internal snapshots, dirty bitmaps or firmware variables. There is no QCOW2 lookup in the VM's disk I/O path.

The [codec](../sdk/qcow2.py) handles standalone [QCOW2 v2 and v3](https://www.qemu.org/docs/master/interop/qcow2.html), holes, explicit zeroes, extended L2 tables and deflate clusters. Zstandard decoding needs Python 3.14 or newer. It rejects backing files, external data, encryption, dirty or corrupt flags and unknown incompatible features. It checks the metadata it uses and bounds decompression per cluster. It is not a general filesystem checker. A small input can expand to the full virtual size. Budget disk space accordingly.

Export writes a standalone v3 disk with 64 KiB data clusters and 16-bit refcounts. On suitable filesystems the codec clones aligned extents. Other filesystems copy in bounded chunks. A disk-only export requires a clean shutdown or application-consistent flush. For a live VM use a [checkpoint](snapshots.md) instead.

<!-- nav -->

---

← [Full operating systems](systems.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Cookbook](cookbook.md) →

<!-- /nav -->
