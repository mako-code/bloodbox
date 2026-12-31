<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" width="440" alt="Bloodbox">
  </picture>
</h1>

<p align="center">
  Experimental microVM sandbox written in <a href="https://blood-lang.org/">Blood</a>
</p>

<p align="center">
  <a href="docs/quickstart.md">Quickstart</a> &nbsp;·&nbsp;
  <a href="https://mako-code.github.io/bloodbox/">Documentation</a> &nbsp;·&nbsp;
  <a href="docs/mcp.md">MCP</a> &nbsp;·&nbsp;
  <a href="docs/cookbook.md">Cookbook</a> &nbsp;·&nbsp;
  <a href="#benchmarks">Benchmarks</a> &nbsp;·&nbsp;
  <a href="SECURITY.md">Security</a>
</p>

Bloodbox gives a coding agent a computer of its own. Each sandbox is a virtual machine with its own Linux kernel, without access to your files or network. You can copy a running machine with its memory and open programs, try something in the copy, and undo it.

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/session-dark.svg">
    <img src="assets/session-light.svg" width="860" alt="A Python session. A variable in a fork of a virtual machine becomes 42 while the original keeps 41. A trial deletes all files, and afterwards they are still there.">
  </picture>
</p>

> [!WARNING]
> **Experimental software.** Bloodbox has no independent security audit. Use it on a private machine with images you trust, and keep it out of shared production environments. Read the [security notes](SECURITY.md) before you run unfamiliar code.

## Features

- **[A kernel of its own](docs/design.md#trust-boundaries).** Every sandbox is a virtual machine on KVM or Apple's Hypervisor.framework.
- **[Fork a running machine](docs/forks.md).** Files, memory, processes and connections inside the machine are copied. Unchanged memory is shared.
- **[Undo anything](docs/rollback.md).** Trials, nested savepoints and edits that only stay if a test passes.
- **[Snapshots](docs/snapshots.md).** Save a prepared machine and continue from it later, as often as you like.
- **[Ready for agents](docs/mcp.md).** An MCP server with 41 tools, and clients for Python, asyncio, Node, Bun and TypeScript.
- **[Closed network](docs/network.md).** A guest reaches only the hosts you name. Every decision is logged.
- **[Remembered commands](docs/remember.md).** Skip an install or build that already ran, and continue from its result.
- **[More than a shell](docs/README.md).** Live interpreters, servers, language servers, Docker, linked VMs and complete Linux systems.

## Install

**Linux** on x86-64, with read and write access to `/dev/kvm`:

```sh
sudo apt-get install -y build-essential clang curl ca-certificates xz-utils bc bison flex \
  libelf-dev libssl-dev libseccomp-dev musl-tools cpio squashfs-tools python3
git clone https://github.com/mako-code/bloodbox.git && cd bloodbox
make
./bloodbox run ubuntu 'id && cat /etc/os-release'
```

**macOS** 15 or later on Apple silicon, with Xcode Command Line Tools and Homebrew:

```sh
brew install llvm lld
git clone https://github.com/mako-code/bloodbox.git && cd bloodbox
make setup
./bloodbox run --snapshot alpine 'uname -m && id'
```

The first build downloads and verifies the compiler, kernel sources and images. The [installation guide](docs/installation.md) covers requirements, optional features and upgrades. The [macOS guide](macos/README.md) lists what is different there.

## Copy a machine, test a fix

This function lives in a running shell. The fork knows it too, and only the fork gets the fix:

```python
from bloodbox import Box

with Box("alpine", checkpoints=True) as base:
    base.write("add.sh", 'echo "$(( $1 - $2 ))"\n')
    base.shell("run_test() { sh add.sh 7 3; }")

    with base.fork() as candidate:
        candidate.edit("add.sh", " - ", " + ")
        assert candidate.shell("run_test")["stdout"] == "10\n"

    assert base.shell("run_test")["stdout"] == "4\n"
```

Run it from the checkout with Python 3.11 or later. Nothing else has to be installed.

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branches-dark.svg">
    <img src="assets/branches-light.svg" width="860" alt="A virtual machine is prepared and saved as a snapshot. Two forks try different fixes, one passes its tests and one is discarded. A trial is undone. The original machine continues unchanged.">
  </picture>
</p>

| You want to | Use |
| --- | --- |
| Run one command without keeping its effects | [Trials](docs/rollback.md#trials) |
| Try several fixes next to each other | [Forks and templates](docs/forks.md) |
| Score hundreds of candidates | [Rollouts](docs/forks.md#rollouts) |
| Pause a task and return tomorrow | [Snapshots](docs/snapshots.md) |

## Connect an agent

Add Bloodbox to any client that supports the [Model Context Protocol](https://modelcontextprotocol.io/). On Linux, with the absolute path of your checkout:

```json
{
  "mcpServers": {
    "bloodbox": {
      "command": "/absolute/path/to/bloodbox",
      "args": ["mcp", "alpine", "--tools", "read,write,exec,patch,trial"]
    }
  }
}
```

The model gets a VM of its own and only the tools you list. It can also [fork its VM](docs/mcp.md#let-the-model-fork-its-vm) to compare fixes, and you [get its changes as a patch](docs/mcp.md#get-the-changes-back).

## Benchmarks

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/benchmarks-dark.svg">
    <img src="assets/benchmarks-light.svg" width="860" alt="Median values with Alpine. Launch in milliseconds: Bloodbox 29, Cloud Hypervisor 183, QEMU 243, Firecracker 436, libkrun 446. Idle memory in MiB: 16, 34, 62, 22, 21. Coding loop in milliseconds: 5.6, 5.2, 6.6, 6.6, 7.9.">
  </picture>
</p>

Medians with Alpine on one AMD EPYC 7763 host, measured on 31 December 2026 with v0.1.9 and 20 launches per runtime. Lower is better.

**Launch does not compare the same work.** Bloodbox starts from a saved boot state, while the others boot a kernel. Without that state, a Bloodbox boot took 96 ms in a short test on the same day. Cloud Hypervisor finished the coding loop about 6% faster with Alpine, and Bloodbox was faster with Ubuntu. Guest kernels, networking and durability settings vary between runtimes.

[All eight VM runtimes](bench/results/overview.md) · [Method and raw data](bench/README.md) · [Python, Node and GCC](bench/results/developer.md) · [M5 Max](macos/bench/results/README.md) · [Engineering report](docs/status.md)

## Documentation

Read it [on the website](https://mako-code.github.io/bloodbox/), with search, or [in this repository](docs/README.md). Each page starts with the simplest example, and the examples run in the tests.

| Topic | Pages |
| --- | --- |
| **Start** | [Installation](docs/installation.md) · [Quickstart](docs/quickstart.md) · [Cookbook](docs/cookbook.md) · [Troubleshooting](docs/troubleshooting.md) |
| **Use a VM** | [Virtual machines](docs/vms.md) · [Commands](docs/commands.md) · [Files](docs/files.md) · [Processes and servers](docs/processes.md) · [Network](docs/network.md) |
| **Copy and undo** | [Undoing changes](docs/rollback.md) · [Forks](docs/forks.md) · [Snapshots](docs/snapshots.md) · [Remembered commands](docs/remember.md) |
| **Connect** | [MCP](docs/mcp.md) · [asyncio](docs/asyncio.md) · [JavaScript](docs/javascript.md) · [Other languages](docs/protocol.md) |
| **Machines** | [Images and projects](docs/images.md) · [Disks](docs/disks.md) · [Docker](docs/docker.md) · [Clusters](docs/clusters.md) · [Full systems](docs/systems.md) · [Cloud images](docs/cloud.md) |
| **Look up** | [Command line](docs/cli.md) · [Python API](docs/api.md) · [Performance](docs/performance.md) · [Architecture](docs/design.md) · [Tests](docs/testing.md) |

## Status and contributing

The [latest release](https://github.com/mako-code/bloodbox/releases) ships as source. Until 1.0, interfaces and checkpoint formats may change between versions.

Bug reports, corrections and reproducible measurements are welcome. [Contributing](CONTRIBUTING.md) explains how to test a change. Report security issues [in private](SECURITY.md#reporting-a-concern).

## License

Bloodbox is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE). You can use, modify and share it for the purposes the license permits. Commercial use outside those terms requires separate permission from the rights holders.

The Linux guest driver ([device.c](guest/device.c), [cpuid.c](guest/cpuid.c) and [direct.h](guest/direct.h)) remains under [GPL-2.0-only](LICENSES/GPL-2.0-only.txt). You can use the shared [memory layout header](host/native/layout.h) under either license. Changes in the [experimental patch](bench/history/development/volume-hints.patch) follow the license of each file they modify. Third-party software downloaded during the build retains its own terms.
