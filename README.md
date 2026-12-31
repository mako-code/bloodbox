<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo-light.svg" width="440" alt="Bloodbox">
  </picture>
</h1>

<p align="center">
  <a href="#start-a-vm">Quick start</a> &nbsp;·&nbsp;
  <a href="#fork-a-running-vm">Fork a VM</a> &nbsp;·&nbsp;
  <a href="#connect-an-agent">MCP</a> &nbsp;·&nbsp;
  <a href="docs/agents.md">SDKs</a> &nbsp;·&nbsp;
  <a href="#measurements">Benchmarks</a> &nbsp;·&nbsp;
  <a href="docs/design.md">Architecture</a> &nbsp;·&nbsp;
  <a href="#license">License</a>
</p>

Bloodbox is an experimental microVM sandbox written in [Blood](https://blood-lang.org/), with a virtual machine monitor in C. It runs Linux guests on KVM and Apple silicon. A running VM can be forked with its shell, open files and memory, and rolled back.

> [!WARNING]
> **Experimental software.** Bloodbox has no independent security audit. Use trusted images and a trusted operator. Keep it off public networks and out of shared production environments. Treat snapshots as sensitive data. Read the [security notes](SECURITY.md) before running unfamiliar code.

The [v0.1.9 prerelease](https://github.com/mako-code/bloodbox/releases/tag/v0.1.9) ships as source. APIs and checkpoint formats may change between builds.

## Start a VM

### Linux · x86-64

The [Blood](https://blood-lang.org/) controller talks to a native C virtual machine monitor that drives KVM directly. On Ubuntu, use an ordinary account with read/write access to `/dev/kvm`. The host needs current Linux headers, seccomp and Landlock ABI 3 or newer. Run these commands from the repository root.

```sh
sudo apt-get install -y build-essential clang curl ca-certificates xz-utils bc bison flex \
  libelf-dev libssl-dev libseccomp-dev musl-tools cpio squashfs-tools python3
make
./bloodbox doctor alpine
./bloodbox run ubuntu 'id && cat /etc/os-release'
```

The first build downloads and verifies the compiler, kernel sources and root filesystems. The default guest has **1 vCPU and 64 MiB of RAM**, a private writable overlay and guest loopback. It has no host mounts, and no network unless you [allow single hosts](docs/network.md). `run` returns the guest exit code and discards the VM.

### macOS · Apple silicon

With macOS 15 or later, Xcode Command Line Tools and Homebrew installed, run these commands from the same repository root.

```sh
brew install llvm lld
make setup
./bloodbox run --snapshot alpine 'uname -m && id'
```

The [native Mac port](macos/README.md) runs arm64 Linux on Hypervisor.framework. Setup prepares snapshots for fast launches. See [what runs on each platform](docs/status.md#what-runs).

## Fork a running VM

This Python example defines a function in a live shell and fixes a broken script in a child VM. Both machines remember the function. Only the child sees the edit.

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

Run it from the checkout with Python 3.11 or newer. The client uses the standard library. On Linux, copy-on-write branches share unchanged pages. For a single throwaway command, `base.trial(cmd)` returns the result and rewinds the guest. [Choose a rollback boundary →](docs/checkpoints.md#pick-the-rollback-boundary)

## Connect an agent

On Linux, point an MCP client at the local `bloodbox` executable over stdio. Replace the path below with the absolute path to the launcher. This example exposes five of the 41 tools.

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

The operator controls VM lifetime and snapshot publication. Tools such as `exec` and `patch` can run arbitrary guest commands. [Review the tool permissions](docs/agents.md#model-context-protocol) before changing the list.

| If your agent needs to… | Use |
| --- | --- |
| Keep a compiler, shell or language server warm | [Python, asyncio, Node, Bun and TypeScript](docs/agents.md#clients) or [JSON Lines](docs/agents.md#requests-and-errors) |
| Try an edit and undo a failed check | [Checked changes](docs/agents.md#inspect-and-edit-a-workspace) and [nested savepoints](docs/checkpoints.md#nested-savepoints) |
| Install packages without opening the network | [An allowlist of hosts](docs/network.md) |
| Let the model try fixes in copies of its VM | [MCP forks](docs/agents.md#let-the-model-fork-its-vm) and [patch export](docs/agents.md#get-the-edits-back) |
| Evaluate many candidates from the same state | [Templates and pools](docs/checkpoints.md#prepare-many-independent-evaluations) or [reusable sessions](docs/checkpoints.md#reusable-sessions) |
| Skip an install or build that already ran | [Remembered commands](docs/checkpoints.md#remember-slow-commands) |
| Pause a task and return later | [Durable snapshots](docs/checkpoints.md#durable-snapshots) and [live processes](docs/agents.md#live-processes) |
| Run a full OS, Docker or connected VMs | [Cloud images](docs/cloud.md), [Docker in a guest](docs/machines.md#run-docker-inside-the-guest) and [private clusters](docs/machines.md#checkpoint-a-private-cluster) |

## Measurements

In a [comparison of eight VM runtimes](bench/results/overview.md) on one AMD EPYC 7763 host, Bloodbox had the lowest median launch time, restore time and idle process memory. Cloud Hypervisor finished the warm five-command coding loop about 6% faster with Alpine.

| Median | Alpine | Ubuntu |
| --- | ---: | ---: |
| Launch | **29.47 ms** | **28.81 ms** |
| Live restore | **31.86 ms** | **34.49 ms** |
| Idle PSS | **16.35 MiB** | **17.38 MiB** |
| Warm coding loop | 5.55 ms | **7.92 ms** |

Launch and restore end at the first verified shell output. PSS measures the resident memory attributed to the VM processes.

The run of 31 December 2026 used v0.1.9, local images and 20 launches per runtime and image. Bold values were the lowest of the eight. Bloodbox launches from a saved boot state, while the others boot a kernel. Without that state, a Bloodbox boot took 96 ms with Alpine and 117 ms with Ubuntu in a short test on the same day. Guest kernels, networking and durability settings vary between runtimes.

[Method and raw data](bench/README.md) · [Python, Node and GCC](bench/results/developer.md) · [M5 Max results](macos/bench/results/README.md) · [Engineering report](docs/status.md)

## Build and verify

Run `make test` for the installed profiles. On Linux, `make verify` builds the extended fixtures and exercises real guests, including Docker and multi-disk systems. Check the [extra dependencies and disk requirements](docs/machines.md#build-profiles) first.

The [verification guide](docs/testing.md) includes OS stress tests, checkpoint integrity checks and a Linux kernel build resumed from a live VM. To compare runtimes, follow the [benchmark instructions](bench/README.md#reproduce-the-comparison) and write new runs to a separate directory.

See [Contributing](CONTRIBUTING.md) to report a bug, propose a change or share a reproducible measurement.

## License

Bloodbox is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE). You can use, modify and share it for the purposes the license permits. Commercial use outside those terms requires separate permission from the rights holders.

The Linux guest driver ([device.c](guest/device.c), [cpuid.c](guest/cpuid.c) and [direct.h](guest/direct.h)) remains under [GPL-2.0-only](LICENSES/GPL-2.0-only.txt). You can use the shared [memory layout header](host/native/layout.h) under either license. Changes in the [experimental patch](bench/history/development/volume-hints.patch) follow the license of each file they modify. Third-party software downloaded during the build retains its own terms.
