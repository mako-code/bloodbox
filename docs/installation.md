# Installation

<!-- toc -->
- [Requirements](#requirements)
- [Install on Linux](#install-on-linux)
  - [Access to KVM](#access-to-kvm)
- [Install on macOS](#install-on-macos)
- [Check the installation](#check-the-installation)
- [Install the clients](#install-the-clients)
- [Optional features](#optional-features)
- [Upgrade](#upgrade)
- [Uninstall](#uninstall)
<!-- /toc -->

Bloodbox runs from a checkout of its repository. One `make` builds the controller, a guest kernel and two small Linux images. Nothing is installed system-wide, and the VMs run as your own user.

## Requirements

| | Linux | macOS |
| --- | --- | --- |
| Processor | x86-64 with KVM | Apple silicon |
| System | A current kernel with seccomp and Landlock ABI 3 (6.2 or later) | macOS 15 or later |
| Access | Read and write access to `/dev/kvm` | None beyond your user |
| Python client | Python 3.11 or later | Python 3.11 or later |
| JavaScript client | Node 20 or later, or Bun | Node 20 or later |

> [!WARNING]
> Bloodbox is experimental and has no independent security audit. Read the [security notes](../SECURITY.md) before you run code you do not trust.

## Install on Linux

These commands are for Ubuntu. Install the build tools, clone the repository and run `make`:

```sh
sudo apt-get install -y build-essential clang curl ca-certificates xz-utils bc bison flex \
  libelf-dev libssl-dev libseccomp-dev musl-tools cpio squashfs-tools python3
git clone https://github.com/mako-code/bloodbox.git
cd bloodbox
make
```

The first build downloads the [Blood](https://blood-lang.org/) compiler, the kernel sources and the root filesystems. It checks each download against a pinned checksum. Later builds only repeat what changed.

### Access to KVM

Your user needs to open `/dev/kvm`. If the check below fails, add yourself to the `kvm` group and log in again:

```sh
test -r /dev/kvm -a -w /dev/kvm && echo "KVM is ready"
sudo usermod -aG kvm "$USER"
```

Inside a cloud VM, the provider has to offer nested virtualization. Bloodbox does not fall back to slower emulation. Without KVM, it stops with an error.

## Install on macOS

With Xcode Command Line Tools and Homebrew installed:

```sh
brew install llvm lld
git clone https://github.com/mako-code/bloodbox.git
cd bloodbox
make setup
```

`make setup` also prepares snapshots of both images, which makes launches faster. Create them again after each upgrade.

The Mac port has a separate virtual machine monitor and supports fewer features. The [macOS guide](../macos/README.md) lists them, and pages in this documentation say where something needs Linux.

## Check the installation

`doctor` boots a VM and reports what is running in it:

<!-- run: Linux -->
```sh
./bloodbox doctor alpine
```

Now run your first command in a VM:

<!-- run: hello from Linux -->
```sh
./bloodbox run alpine 'echo hello from $(uname -s)'
```

If one of them fails, see [troubleshooting](troubleshooting.md).

## Install the clients

You can import the Python and JavaScript clients straight from the checkout. To use them from another project, install them from its path:

```sh
pip install -e /path/to/bloodbox      # the Python module and the bloodbox command
npm install /path/to/bloodbox         # import { Box } from "bloodbox"
```

Neither package is published to a registry. The kernel, guest and images stay in the checkout, so keep it in place. Neither client has any dependencies.

## Optional features

The base build covers most of this documentation. Some features need another guest kernel or image. Build them once:

| Feature | Command |
| --- | --- |
| [Python, Node and GCC images](images.md#developer-images) | `scripts/dev-images.sh --missing python node gcc` |
| [More than one virtual CPU](vms.md#memory-and-cpus) | `make smp` |
| [Network access](network.md), [linked VMs](clusters.md) | `make link` |
| [Data volumes](disks.md) | `make storage` |
| [Docker in a VM](docker.md) | `make containers` |
| [Full operating systems](systems.md) | `make systems` |
| [Debian and Ubuntu cloud images](cloud.md) | `make cloud-images` |
| [Templates in Node and Bun](javascript.md#shared-memory-and-templates) | `make node-templates` |

Several of these need more packages:

```sh
sudo apt-get install -y git e2fsprogs zstd fakeroot skopeo umoci \
  acpica-tools erofs-utils squashfs-tools-ng nodejs node-typescript \
  genisoimage qemu-utils
```

Each kernel configuration has its own source tree in `.tools`, so all of them together take tens of GiB. `JOBS=8` limits the parallel jobs of one kernel build.

## Upgrade

Fetch the new version and build it:

```sh
git fetch --tags
git checkout v0.1.11
make
```

The [releases page](https://github.com/mako-code/bloodbox/releases) lists the changes. Until 1.0, interfaces and checkpoint formats may change between versions. A snapshot needs the kernel and image it was made with, so treat snapshots as something you can create again.

## Uninstall

Everything is in the checkout. `.tools` holds downloads and build trees, `build` the finished kernels and images, and `state` your snapshots and volumes. Close all VMs, then delete the directory.

<!-- nav -->

---

[All pages](README.md) &nbsp;·&nbsp; [Quickstart](quickstart.md) →

<!-- /nav -->
