# Full operating systems

<!-- toc -->
- [Boot a system](#boot-a-system)
- [Run commands](#run-commands)
  - [How the service is protected](#how-the-service-is-protected)
- [Reboot and shut down](#reboot-and-shut-down)
- [Snapshots and forks](#snapshots-and-forks)
  - [Save only a disk](#save-only-a-disk)
- [Options](#options)
- [Use the console](#use-the-console)
- [A binary port](#a-binary-port)
- [Import a kernel](#import-a-kernel)
<!-- /toc -->

A `Box` runs your tools on a minimal guest. A `System` boots a complete operating system from its own disk, with its own init, services, users and kernel. Use it to test systemd units, packages, boot processes or anything that has to survive a reboot.

Systems need Linux.

## Boot a system

`make systems` builds two small disks, Alpine with BusyBox and Ubuntu with systemd. Import the one you want:

```sh
make systems
./bloodbox volume import ubuntu-root build/systems/ubuntu.ext4
./bloodbox system run ubuntu-root 'systemctl is-system-running --wait' --cpus 2 --memory 768
```

<!-- needs: systems smp -->
```python
from bloodbox import System

with System("ubuntu-root", cpus=2, console="hvc0", port="agent") as vm:
    vm.wait_agent()
    print(vm.exec("cat /proc/1/comm")["stdout"])  # => systemd
    print(vm.exec("id -un")["stdout"])  # => bb-agent
```

The disk is a [volume](disks.md), so the system works on a private copy. For official Debian and Ubuntu images, see [cloud images](cloud.md).

> [!WARNING]
> These two disks open a root shell on their console without a password. They are for tests. Give the console only to programs you trust.

## Run commands

There are two ways into a system:

| | Guest service | Operator console |
| --- | --- | --- |
| Open with | `port="agent"`, then `wait_agent()` | `expect(b"bb# ")` |
| Commands run as | `bb-agent`, without privileges | Root, in the test disks |
| Methods | `exec`, `popen`, files, jobs, `agent_shell` | `shell`, `console` |
| Command line | `system exec` | `system run`, `system console` |
| Suitable for a model | Yes | No |

With the service, a system has nearly the same methods as a `Box`: files, groups, jobs, processes, servers, trials, forks and rollouts. The exceptions are workspace changes and patch export.

```sh
./bloodbox system exec ubuntu-root 'printf saved >note' --cpus 2 --save session
./bloodbox system exec ubuntu-root 'cat note' --cpus 2 --snapshot session
```

`wait_agent()` lets the system boot until the service answers, for up to 120 seconds, and returns the boot messages. The service can be ready before cloud-init or a login prompt, so wait for those separately if you need them. To use the console as well, wait for its prompt first, then for the service.

### How the service is protected

The [service](../guest/service.h) talks to the VMM over its own virtual serial port. It needs no network, login or SSH key. It starts as root to open its devices, then checks its account and private `/workspace`, drops all groups and capabilities, switches to user 55000 and forbids new privileges. It refuses to start without cgroup v2 and a driver for the VM generation ID.

The service and the programs it starts are the same user, so its answers do not prove who is asking. Do not mix tenants in one system.

## Reboot and shut down

<!-- needs: systems smp -->
```python
from bloodbox import System

with System("ubuntu-root", cpus=2, memory=768) as vm:
    vm.expect(b"bb# ", timeout_ms=60000)
    vm.shell("printf retained > /root/note")

    stop = vm.wait_halt("systemctl reboot\n")
    print(stop.reason)  # => reset

    vm.power_cycle()
    vm.expect(b"bb# ", timeout_ms=60000)
    print(vm.shell("cat /root/note")["stdout"])  # => retained
    print(vm.wait_halt("systemctl poweroff\n").reason)  # => poweroff
```

`wait_halt` sends your input to the console and waits until the machine stops. The reason is `reset`, `poweroff`, `crash` or `unknown`. If it times out, call it again without input, so that the command does not run twice. On Alpine, the commands are `reboot` and `poweroff`.

`power_cycle()` starts the halted machine again with the same disks. Memory, processes and handles are new, as with a real computer. Release a [mark](rollback.md#marks) first, and take a snapshot if you want to return to the earlier state. `power_cycle(force=True)` cuts the power of a running system. Writes that were not flushed can be lost.

## Snapshots and forks

Snapshots, forks and marks work [as with a `Box`](forks.md) and include all disks, open connections and device state. Call `wait_agent()` before you create a template, so that each branch starts with a ready service:

<!-- needs: systems smp -->
```python
from bloodbox import System

with System("ubuntu-root", cpus=2, console="hvc0", port="agent") as vm:
    vm.wait_agent()
    with vm.popen("cat") as process:
        with vm.template(storage="file") as template, template.branch() as child:
            copy = child.attach_process(process.id)
            print(copy.communicate(b"branch").stdout)  # => b'branch'
        print(process.communicate(b"parent").stdout)  # => b'parent'
```

The boot arguments and the choice of console are saved with a snapshot. The kernel profile must still be there. Without the service, use a Python function as the `probe` of a pool.

### Save only a disk

`save_disk(name)` publishes the disk without memory or processes. A system that starts from it boots normally. Shut down first, or use `--poweroff`:

```sh
./bloodbox system run ubuntu-root 'printf saved >note' --poweroff --save-disk saved-root
```

Without `--poweroff`, `system run` and `system exec` flush the disk but leave the system running. The copy may then need to repair its journal at the next boot.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `cpus`, `memory` | 1, 512 MiB | At least 256 MiB with the distribution kernel |
| `kernel` | `"ubuntu"` | A [kernel profile](#import-a-kernel). `None`, or `--fast`, is the compact kernel, with 128 MiB by default and at least 64 |
| `drives` | none | Up to three [more disks](disks.md#several-disks) |
| `boot_args` | none | More kernel arguments, for example another `root=` |
| `console` | `"ttyS0"` | `"hvc0"` is the faster [Virtio console](#use-the-console) |
| `port` | none | `"agent"` for the service, `"raw"` for [your own protocol](#a-binary-port) |

By default, the kernel is started with `root=/dev/vda rw rootwait`, `console=ttyS0,115200` and `pci=off`.

Bloodbox starts Linux directly. There is no BIOS, UEFI, PCI passthrough or GPU, and no boot menu. Windows, nested virtualization inside the guest and moving a running VM to a different processor are not supported.

## Use the console

For yourself, there is an interactive console. Ctrl-] disconnects:

```sh
./bloodbox system console ubuntu-root --reboots 2
```

In a program, `expect(marker)` reads until some text appears and `console(data)` sends input and returns what is there. `shell(command)` runs a command at the root prompt of the test disks.

`console` sends at most 4,096 bytes per call and reports in `accepted` how many arrived. Send the rest again. `expect` does this for you, and a marker can be split over several reads. With `until`, bytes after the marker stay for the next call. `more_input=True` returns as soon as there is space for more.

`ttyS0` is an emulated serial port that every kernel supports. A MiB can take minutes. `hvc0` transfers whole buffers, but needs the Virtio console driver in the guest. Both are terminals: Linux can echo or change bytes, and with `hvc0`, some kernels treat Ctrl-O as the start of a [system request](https://github.com/torvalds/linux/blob/v6.18/drivers/tty/hvc/hvc_console.c), which can reboot the guest. Never send unknown binary data to a console.

While the service runs commands, old console output can be dropped. `info()["console_dropped_bytes"]` counts it. Write important logs to a file.

## A binary port

With `port="raw"`, your own program in the guest gets a channel for any bytes. Find the entry in `/sys/class/virtio-ports/vport*/name` that contains `org.bloodbox.port`, and open the matching device in `/dev`.

On the host, `port_io(data)` exchanges up to 256 KiB in each direction and returns `data`, `accepted`, `running`, `connected` and `console_full`. If `console_full` is true, read the console, because the guest is waiting for it. `port_expect(marker)` works like `expect`. Unread data is part of a snapshot. Data that you have already received is not.

## Import a kernel

You can boot a `System` or a `Box` with your own kernel:

```sh
./bloodbox kernel list
./bloodbox kernel import custom /path/to/bzImage \
  --module /path/to/overlay.ko --boot-initrd /path/to/initramfs
./bloodbox run --kernel custom alpine 'uname -r'
```

It has to be an x86-64 kernel with boot protocol 2.12 or later. It needs Virtio MMIO block devices and the file systems you use, and a `System` also needs ACPI and a serial console. `--module` adds an uncompressed module for the tool agent and can be repeated, in the order of their dependencies. `--boot-initrd` is only for a `System`. Enable the driver for the VM generation ID, so that [copies get new randomness](design.md#clocks-and-clone-identity).

`make compat` builds the profile `ubuntu`, which is the kernel of the distribution.

<!-- nav -->

---

← [Linked VMs and clusters](clusters.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Cloud disks on Linux](cloud.md) →

<!-- /nav -->
