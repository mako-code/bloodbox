# Virtual machines

<!-- toc -->
- [Create a VM](#create-a-vm)
  - [What the guest looks like](#what-the-guest-looks-like)
- [Memory and CPUs](#memory-and-cpus)
- [One VM, one request at a time](#one-vm-one-request-at-a-time)
- [Pause, stop and start](#pause-stop-and-start)
- [Limit host resources](#limit-host-resources)
- [Inspect a VM](#inspect-a-vm)
  - [Metrics](#metrics)
- [Errors](#errors)
- [All options](#all-options)
<!-- /toc -->

A `Box` is a virtual machine with a small Linux guest, a private file system and an agent that runs your commands. This page covers how to create, size, observe and close one.

## Create a VM

Pass the name of an [image](images.md). `alpine` and `ubuntu` come with the base build:

```python
from bloodbox import Box

with Box("ubuntu") as vm:
    print(vm.exec("whoami")["stdout"])  # => agent
```

The `with` block closes the VM, even after an exception. If you cannot use one, call `close()` yourself:

```python
vm = Box("alpine")
try:
    vm.exec("true")
finally:
    vm.close()
```

Closing a VM discards everything in it. To keep something, [copy the files out](files.md#large-files), [export a patch](files.md#export-your-changes) or [take a snapshot](snapshots.md).

### What the guest looks like

| | |
| --- | --- |
| User | An unprivileged user with UID 1000 and no capabilities |
| Directory | `/workspace`, which is also `$HOME` |
| Root file system | Read-only image with a private writable layer in memory |
| Network | Only `127.0.0.1` inside the guest, until you [allow hosts](network.md) |
| Host files, sockets, environment | Not visible |

The writable layer can use up to half of the guest's memory. A project that writes a lot needs a larger VM or a [data volume](disks.md).

## Memory and CPUs

`memory` is in MiB. `cpus` is the number of virtual CPUs. More than one needs the kernel from `make smp`:

<!-- needs: smp -->
```python
with Box("alpine", memory=256, cpus=2) as vm:
    print(vm.exec("nproc")["stdout"])  # => 2
```

The default of 64 MiB is enough for a shell and small tools. Interpreters and compilers need more. 256 MiB is a good start for Python, 512 to 1024 MiB for Node with dependencies or a compiler.

Memory is allocated when the guest uses it, so an idle VM costs far less than its limit. On Linux, up to 32 CPUs and 65,536 MiB are supported.

## One VM, one request at a time

A VM handles your requests one after another, so each command sees the finished result of the previous one. To run work at the same time, choose one of these:

- [Several forks](forks.md), when the tasks must not affect each other.
- [Background jobs](processes.md#background-jobs), when they belong together in one machine.
- [Several VMs in asyncio](asyncio.md), when your own program is asynchronous.

A Linux VM only runs while a call is active. Between calls its CPUs stand still and it uses no host CPU time. Guest clocks skip the waiting time as well, so a program does not run into a timeout because a model was thinking for a minute. Pass `clock="wall"` if the guest should see the time that passed outside.

If programs must continue between your calls, see [keep the VM running](processes.md#keep-the-vm-running). On macOS, the VM always runs.

## Pause, stop and start

`pause()` stops the machine and `resume()` continues it. `stop()` discards it but keeps the `Box`, and `boot()` starts a new machine with the same settings:

```python
vm.write("note", "gone after a boot")
vm.stop()
vm.boot()
print(vm.exec("test -e note")["ok"])  # => False
```

To free the memory of a VM and return to exactly this point later, [park it](snapshots.md#park-a-vm).

## Limit host resources

A guest cannot use more memory than you give it. `limits` also bounds what the whole VM process may take from the host:

<!-- needs: limits -->
```python
with Box("alpine", memory=128, limits={"cpus": 0.5, "memory": 512}) as vm:
    print(vm.exec("echo limited")["stdout"])  # => limited
```

`cpus` counts host CPUs and can be a fraction. `memory` is in MiB, includes the memory of the guest and allows no swap. Leave about 32 MiB above the size of the guest.

A VM that exceeds its memory limit is ended, and other VMs continue. Forks get the same limits, each in a scope of its own. The limits use systemd user scopes on Linux and add roughly 50 ms to a launch.

## Inspect a VM

`info()` returns the configuration and state without running anything in the guest:

```python
info = vm.info()
print(info["memory_mib"], info["vcpus"])  # => 64 1
```

It also shows which optional features are active, for example `prefetch`, `burst_us` or `savepoint_depth`. Check it after you restore an old snapshot, because that has the abilities it was saved with.

### Metrics

On Linux, `metrics()` reads the clocks of the controller and the counters of KVM. It never runs the guest, so you can also use it on a paused VM:

```python
start = vm.metrics()
vm.checked("exec", cmd="printf ready")
end = vm.metrics()

cpu_us = end["cpu_us"] - start["cpu_us"]
if "vcpu" in start and "vcpu" in end:
    exits = end["vcpu"]["exits"] - start["vcpu"]["exits"]
```

| Field | Meaning |
| --- | --- |
| `elapsed_us` | Time since the controller started |
| `cpu_us` | CPU time of the controller and all its threads, including the guest's CPUs. It can exceed the elapsed time |
| `instance` | Identifies this machine within its controller. A new boot or a restore starts new counters, a rewind keeps them |
| `vcpu` | Events of all virtual CPUs: exits, port and memory I/O, halts, interrupts, page faults and more. Subclasses can overlap |
| `mmu` | Current memory mappings by page size, and TLB flushes |

Take a new baseline after you replace the VM or open a fork. A host without a full set of counters leaves out the group. To measure memory, use the proportional set size (PSS) of the process or a cgroup, not the mapping counts.

## Errors

| What happened | What you see |
| --- | --- |
| A command exits with a nonzero code | A result with `ok: False`. No exception |
| A command runs out of time | A result with `timed_out: True`. The VM stays usable |
| A file helper such as `read` or `write` fails | `ToolError`, with the full reply in `error.result` |
| An option or argument is wrong | `ValueError`, before anything runs |
| The VM or its controller ends | `RuntimeError`. Start a new VM or open a snapshot |

> [!IMPORTANT]
> If the connection breaks in the middle of a command, you cannot know whether it finished. Do not repeat something with side effects until you have checked.

## All options

| Option | Default | Purpose |
| --- | --- | --- |
| `image` | `"alpine"` | [Image](images.md) of the root file system |
| `memory` | 64 | Guest memory in MiB. 256 on macOS, 512 with `kernel`, 1024 with `docker` |
| `cpus` | 1 | Virtual CPUs |
| `workspace` | `None` | [Packed project](images.md#bring-your-project) for `/workspace` |
| `volume` | `None` | [Data volume](disks.md) at `/data` |
| `allow_hosts` | `None` | [Hosts the guest may reach](network.md) |
| `limits` | `None` | [Host resource limits](#limit-host-resources) |
| `snapshot` | `None` | Name of a [snapshot](snapshots.md) to open |
| `remember` | `False` | [Reuse the results of slow commands](remember.md) |
| `docker` | `False` | [Docker engine](docker.md) in the guest |
| `kernel` | `None` | [Named kernel profile](systems.md#import-a-kernel) |
| `link` | `None` | [Private connection](clusters.md) to another VM |
| `checkpoints` | platform | Always on with Linux. Pass `True` on macOS to use forks and rollback |
| `clock` | `"active"` | `"wall"` lets guest clocks include waiting time |
| `transport` | `"auto"` | `"shared"` memory or `"pipe"` to the controller |
| `disk` | `None` | Persistent root disk on macOS |

The options `boot`, `restore`, `mitigations`, `burst_us`, `prefetch`, `ram_readahead`, `page_policy`, `page_reporting`, `sparse_ram`, `observe`, `seedable` and `disk_mode` are for tuning. [Performance](performance.md) explains when they help.

<!-- nav -->

---

← [Quickstart](quickstart.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Running commands](commands.md) →

<!-- /nav -->
