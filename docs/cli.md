# Command line reference

<!-- toc -->
- [run](#run)
- [mcp](#mcp)
- [serve](#serve)
- [doctor and images](#doctor-and-images)
- [pack and direct](#pack-and-direct)
- [snapshot](#snapshot)
- [volume](#volume)
- [system](#system)
- [cluster](#cluster)
- [kernel and tune](#kernel-and-tune)
- [Environment variables](#environment-variables)
<!-- /toc -->

Run `./bloodbox` from the checkout. It also works with an absolute path from any directory, and as `bloodbox` after you have [installed the Python client](installation.md#install-the-clients).

| Command | Purpose |
| --- | --- |
| [`run`](#run) | Run one command in a new VM |
| [`mcp`](#mcp) | Serve a VM to a model |
| [`serve`](#serve) | Serve a VM to a program |
| [`doctor`](#doctor-and-images) | Boot an image and check it |
| [`images`](#doctor-and-images), [`pack`](#pack-and-direct), [`direct`](#pack-and-direct) | Images and projects |
| [`snapshot`](#snapshot) | Saved VMs |
| [`volume`](#volume) | Disks |
| [`system`](#system) | Full operating systems |
| [`cluster`](#cluster) | Groups of VMs |
| [`kernel`](#kernel-and-tune), [`tune`](#kernel-and-tune) | Kernels and startup profiles |

`--help` after `run` or any command of the lower half lists its options. On macOS, `run`, `serve`, `snapshot` and `images` exist, with [their own options](../macos/README.md).

## run

```text
./bloodbox run [OPTIONS] IMAGE 'COMMAND'
./bloodbox run [OPTIONS] IMAGE -- PROGRAM [ARG...]
```

Starts a VM, streams the output of the command and exits with its status. The VM ends with the command, or when nobody reads the output any more.

| Option | Effect |
| --- | --- |
| `--memory MIB`, `--cpus N` | [Size of the VM](vms.md#memory-and-cpus) |
| `--timeout SECONDS` | Stop the command and exit with 124. There is no limit by default |
| `--env NAME=VALUE` | Set a variable. Can be repeated |
| `--cwd PATH` | Directory below `/workspace` |
| `-i`, `--stdin` | Pass standard input to the command |
| `--workspace NAME` | Start with a [packed project](images.md#bring-your-project) |
| `--volume NAME` | Attach a [volume](disks.md) at `/data` |
| `--kernel NAME` | Use a [kernel profile](systems.md#import-a-kernel) |
| `--patch FILE` | Write the changes in `/workspace` as a Git patch, whatever the exit status |
| `--save NAME` | Keep the VM as a [snapshot](snapshots.md) |
| `--allow HOST` | [Allow HTTP and HTTPS](network.md) to a host. Can be repeated |
| `--network-log FILE` | Append the decisions of the proxy as JSON lines |
| `--limit-cpus N`, `--limit-memory MIB` | [Limits on the host](vms.md#limit-host-resources) |
| `--lean`, `--cold` | [Startup variants](performance.md#cached-startup) |
| `--no-mitigations` | [Faster system calls](performance.md#faster-system-calls) |

## mcp

```text
./bloodbox mcp [OPTIONS] IMAGE [SNAPSHOT] [--tools NAME,...]
```

Speaks the [Model Context Protocol](mcp.md) on standard input and output.

| Option | Effect |
| --- | --- |
| `--memory`, `--cpus`, `--workspace`, `--volume`, `--kernel` | As for `run` |
| `--allow`, `--limit-cpus`, `--limit-memory` | As for `run` |
| `--network-log FILE` | As for `run`. Not together with `--forks` or `--patch` |
| `--forks N` | Let the model [copy its VM](mcp.md#let-the-model-fork-its-vm), up to 64 times |
| `--patch FILE` | Write the changes when the session ends |
| `--tools NAME,...` | [Select the tools](mcp.md#choose-the-tools). Goes after the image |

## serve

```text
./bloodbox serve [OPTIONS] IMAGE [SNAPSHOT]
```

Speaks the [JSON Lines protocol](protocol.md) on standard input and output. The options are `--memory`, `--cpus`, `--workspace`, `--volume` and `--kernel`.

## doctor and images

`./bloodbox doctor IMAGE` boots an image and prints its distribution, kernel and free memory. `./bloodbox images` lists the installed ones.

## pack and direct

| Command | Effect |
| --- | --- |
| `pack NAME REPOSITORY [REVISION]` | Turn a commit into a project image |
| `pack NAME --directory PATH` | The same for a directory as it is |
| `direct IMAGE` | Create [`IMAGE-dax`](images.md#map-an-image-directly) |

## snapshot

```text
./bloodbox snapshot create IMAGE NAME [--setup COMMAND] [--warmup COMMAND]
./bloodbox snapshot run IMAGE NAME COMMAND
./bloodbox snapshot clone IMAGE NAME DESTINATION [--setup COMMAND]
./bloodbox snapshot diff|verify|show|delete IMAGE NAME
./bloodbox snapshot list [--image IMAGE]
```

`--memory`, `--cpus`, `--volume`, `--workspace`, `--kernel` and `--docker` have to match the saved VM. `--no-sync` skips waiting for the disk, `--timeout-ms` limits a command, `--clock wall` includes waiting time in guest clocks, and `--disk-mode` selects [where writes go](disks.md#where-private-writes-go). See [snapshots](snapshots.md).

## volume

```text
./bloodbox volume create NAME [--size MIB]
./bloodbox volume import|export NAME PATH [--format raw|qcow2]
./bloodbox volume seed NAME --user-data FILE | --agent [OPTIONS]
./bloodbox volume show|delete NAME
./bloodbox volume list
```

The default size is 512 MiB. `seed` creates a disk with the first-boot configuration of a [cloud image](cloud.md). Its options are `--hostname`, `--instance-id`, `--network-config`, `--vendor-data` and `--vmgenid`.

## system

```text
./bloodbox system console|run|exec|mcp DISK [COMMAND] [OPTIONS]
```

| Command | Effect |
| --- | --- |
| `console` | Open an interactive console. Ctrl-] disconnects. `--reboots N` allows N restarts |
| `run` | Run a command at the root prompt of a test disk. `--poweroff` shuts down before saving |
| `exec` | Run a command through the [guest service](systems.md#run-commands) |
| `mcp` | Serve the system to a model, with `--tools` |

| Option | Effect |
| --- | --- |
| `--memory`, `--cpus` | Size of the VM |
| `--kernel NAME`, `--fast` | Kernel profile, or the compact kernel |
| `--boot-args TEXT` | More kernel arguments |
| `--console ttyS0`, `hvc0` | Type of console |
| `--drive NAME` | Another disk. Can be used three times |
| `--snapshot NAME` | Continue from a snapshot |
| `--save NAME` | Save the VM as a snapshot |
| `--save-disk NAME`, `--save-drive INDEX NAME` | Save the root or another disk |
| `--timeout-ms`, `--boot-timeout-ms` | Limits for the command and for the service to start |

See [full operating systems](systems.md).

## cluster

```text
./bloodbox cluster create NAME --node NAME IMAGE ... [--setup NODE COMMAND]
./bloodbox cluster run NAME NODE COMMAND [--save NEW]
./bloodbox cluster show|verify|delete NAME
./bloodbox cluster list
```

`--memory`, `--cpus` and `--kernel` apply to every node. See [clusters](clusters.md#save-a-cluster).

## kernel and tune

| Command | Effect |
| --- | --- |
| `kernel list` | List the kernel profiles |
| `kernel import NAME PATH` | [Import a kernel](systems.md#import-a-kernel), with `--module` and `--boot-initrd` |
| `tune IMAGE --warmup COMMAND` | Learn [what a command needs](performance.md#prepare-the-first-command). `--clear` removes the profile |

## Environment variables

Command line options set these for you. They are useful in service files and for programs that start `serve` themselves:

| Variable | Option |
| --- | --- |
| `BLOODBOX_MEMORY_MIB`, `BLOODBOX_CPUS` | `--memory`, `--cpus` |
| `BLOODBOX_WORKSPACE`, `BLOODBOX_VOLUME`, `BLOODBOX_KERNEL` | `--workspace`, `--volume`, `--kernel` |
| `BLOODBOX_BOOT` | `lean` or `cold` |
| `BLOODBOX_MITIGATIONS` | `off` |
| `BLOODBOX_COMPRESSION` | `zstd` for smaller images during an import |

<!-- nav -->

---

← [Troubleshooting](troubleshooting.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Python API reference](api.md) →

<!-- /nav -->
