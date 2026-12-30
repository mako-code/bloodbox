# Linux images, machines and devices

[← Bloodbox](../README.md) · [Profiles](#build-profiles) · [Workspaces](#bring-a-project) · [Full OS](#boot-an-operating-system) · [Kernels](#import-a-kernel) · [Networks](#link-two-vms) · [Clusters](#checkpoint-a-private-cluster) · [Docker](#run-docker-inside-the-guest)

Choose the environment by what needs to survive the call. A `Box` starts the tool agent on a root filesystem. A `System` boots an independent operating system from an entire disk. Both run in KVM. The [Apple silicon build](../macos/README.md) has its own hardware requirements, image format and API limits.

## Build profiles

The [base install](../README.md#start-a-vm) builds the single-vCPU Linux guest. On Ubuntu, install the additional tools for the features you need. The build downloads trusted inputs. Keep `.tools`, `build` and `state` on private local storage.

```sh
sudo apt-get install -y git e2fsprogs zstd fakeroot skopeo umoci \
  acpica-tools erofs-utils squashfs-tools-ng nodejs node-typescript \
  genisoimage qemu-utils
make smp storage link
make compat systems
make direct
make containers
```

Each kernel configuration has its own source tree under `.tools`. Multi-profile builds can occupy tens of GiB. Set `JOBS=8` to bound parallelism within a kernel build. An outer `make -j` may run multiple kernel builds at once. Check free disk and memory before the complete test or comparison builds. A current `mkfs.erofs` with tar input and `--fsalignblks` support is required for direct images. The SDK type checks require a TypeScript compiler with `esnext.disposable` support.

| Environment | Build | Default / minimum RAM in MiB | Guest entry |
| --- | --- | ---: | --- |
| `Box("alpine")` or `Box("ubuntu")` | `make` | 64 / 32 | Tool agent, compact kernel |
| `Box(cpus=4)` | `make smp` | 64 / 64 | SMP compact kernel |
| `Box(volume=name)` | `make storage` | 64 / 64 | Ext4 at `/data` |
| `Box(link=pair.left)` | `make link` | 64 / 64 | Private Ethernet endpoint |
| `Box("python-dax")` | `make direct` and convert the image | 64 / depends on image | Read-only EROFS with direct access |
| `Box("ubuntu", kernel="ubuntu")` | `make compat` | 512 / 256 | Distribution bzImage, Virtio devices and tool agent |
| `Box("docker", docker=True)` | `make containers` | 1024 / 512 | Separate kernel, initrd and guest Docker daemon |
| `System(root)` | `make systems` | 512 / 256 | Distribution kernel, real init and serial console |
| `System(root, kernel=None)` | `make systems` | 128 / 64 | Compact system kernel with ACPI and serial console |

Linux supports 1–32 vCPUs and up to 65,536 MiB of configured memory. Actual limits also depend on KVM capabilities, host physical-address width, host resources, guest drivers and image needs. The 64 GiB and 128 GiB disk tests run on a host with sufficient address bits. See the [capacity tests](testing.md). The minimum RAM for booting a kernel does not guarantee that a particular program can run.

Some nested Intel hosts refuse to run a vCPU for a moment, mostly with many vCPUs on few host CPUs. We saw this on GitHub runners with a Xeon 6975P-C. The same vCPU runs unchanged on a later attempt, so the cause is probably the virtualization below Bloodbox. Bloodbox repeats the attempt until the time limit of the call.

## Filesystems and toolchains

The root `IMAGE` selects `build/IMAGE.sqfs` or a converted `build/IMAGE.erofs`. It is independent of the kernel selection. To use the Ubuntu distribution kernel with Alpine userland, run `BLOODBOX_KERNEL=ubuntu ./bloodbox run alpine 'uname -r && cat /etc/os-release'`.

```sh
./bloodbox images
scripts/dev-images.sh --missing python node gcc
BLOODBOX_MEMORY_MIB=256 ./bloodbox run python 'python -c "print(sum(range(101)))"'
./bloodbox direct node
BLOODBOX_MEMORY_MIB=256 ./bloodbox run node-dax 'node -p "process.version"'
```

Images are compressed with LZ4, which starts large programs sooner. Set `BLOODBOX_COMPRESSION=zstd` while importing for files that are about a quarter smaller. `make dev-images` adds the pinned developer images, including Go, Java, Ruby, Rust and Debian. The `python` image has a [compiled standard library](testing.md#python-startup), and `python-plain` is the official one. Do the same for your own Python image with `python -m compileall`, because programs in a read-only image are otherwise compiled at every start. `make service-images` prepares PostgreSQL, Redis and nginx. `make build/typescript.sqfs build/guest-gopls` prepares the real language server fixtures. The application images are local Linux/amd64 root filesystems. The host can import another trusted registry filesystem or flattened tarball.

```sh
scripts/oci.sh mypython docker.io/library/python:3.13-alpine
scripts/image.sh myroot /path/to/verified-rootfs.tar.gz
```

Prefer immutable digests over mutable example tags. The OCI importer unpacks rootlessly, normalizes ownership to root and omits extended attributes. Bloodbox uses its own launch environment and ignores OCI entrypoints, metadata, port claims and volumes. Provide ordinary Linux directories, required libraries, a usable `/bin/sh` and offline dependencies. Replacing an image can invalidate existing checkpoints. Keep the inputs of any checkpoint you want to restore.

`./bloodbox direct IMAGE` converts an installed SquashFS through a tar stream without mounting it. The optional EROFS root trades disk space for shared read-only mappings of code and data. Linux still uses private memory for writable copies and the upper layer. A compact DAX guest needs at least 64 MiB and enough memory for page metadata, approximately 32 MiB plus 2 MiB per 128 MiB of the image, rounded up by image chunk. Budget additional RAM for the program. DAX uses the dedicated compact kernel, excludes the distribution kernel and Docker modes, and may slow repeated launches. [Measurements](../bench/README.md) include cold launches and repeated execution.

## Bring a project

```sh
./bloodbox pack demo /path/to/repository HEAD
BLOODBOX_WORKSPACE=demo ./bloodbox run alpine 'pwd && ls -la'
```

The Git path uses `git archive`, so it includes committed content and honors archive attributes. It omits uncommitted changes and repository history. `./bloodbox pack demo --directory /path/to/clean/staging` takes a directory including dotfiles. Inspect the input for credentials before packing it. Use a fresh name to keep older snapshots usable.

`Box(workspace="demo")` overlays a private writable layer at `/workspace`. There is no host bind mount. The root and project images can each occupy up to 16 GiB. The writable tmpfs can use up to 50% of guest memory. A separate `/dev/shm` mount can use up to 12%. Both compete with processes for RAM. The agent starts tools as UID/GID 1000 with a fixed environment including `HOME=/workspace`. Existing numeric identities in each distribution are retained. The guest adds a locked account when no matching account or conflicting name exists.

## Boot an operating system

`make systems` builds two offline boot disks. Alpine runs BusyBox init. Ubuntu runs systemd, D-Bus and a serial shell. The build provisions Ubuntu packages inside a VM. These are development fixtures with **automatic root shells on the selected console**. Give console access only to trusted controllers. For a distribution's own cloud image, kernel and boot files see [cloud disks](cloud.md).

```sh
./bloodbox volume import alpine-root build/systems/alpine.ext4
./bloodbox volume import ubuntu-root build/systems/ubuntu.ext4
./bloodbox system run alpine-root 'cat /etc/os-release' --fast
./bloodbox system run ubuntu-root 'systemctl is-system-running --wait' --cpus 2 --memory 768
./bloodbox system run alpine-root 'printf saved >note' --fast --poweroff --save-disk saved-root
./bloodbox system console alpine-root --fast --reboots 2
```

Use Ctrl-] to disconnect the interactive console. Raw terminal output can contain control sequences. In fixture mode `system run` waits for `bb# ` and uses a nonce to delimit the shell command's output and status. `--save NAME` captures the live machine, `--save-disk NAME` publishes the private root disk, and `--drive DATA --save-drive 1 COPY` attaches and publishes a second drive. Names must be unused. The run command issues `sync` before disk-only exports. [Snapshot and disk semantics](checkpoints.md) explain the different guarantees.

Use `--poweroff` to ask the fixture to shut down before exporting. A checkpoint saved in this state also restores halted. Interactive `--reboots N` permits up to N guest reset requests to start a new kernel on the existing disks. A poweroff ends the console.

```python
from bloodbox import System

with System("ubuntu-root", cpus=2, memory=768) as vm:
    vm.expect(b"bb# ", timeout_ms=60000)
    assert vm.shell("systemctl is-system-running --wait", timeout_ms=60000)["ok"]
    vm.mark()
    assert vm.shell("printf changed >/root/private-state")["ok"]
    vm.rewind()
    assert vm.shell("test ! -e /root/private-state")["ok"]
    vm.unmark()
    vm.shell("printf retained >/root/note")
    stop = vm.wait_halt("systemctl reboot\n")
    assert stop.reason == "reset"
    vm.power_cycle()
    vm.expect(b"bb# ", timeout_ms=60000)
    assert vm.shell("cat /root/note")["stdout"] == "retained"
    assert vm.wait_halt("systemctl poweroff\n").reason == "poweroff"
```

`wait_halt` sends only the supplied serial input and returns the halt `reason`, output `data` and input bytes `accepted`. On a timeout continue waiting with empty input. Sending the line again may run it twice. The fixture commands are `reboot` and `poweroff` on Alpine, and `systemctl reboot` and `systemctl poweroff` on Ubuntu. A guest without a console shell needs its own shutdown protocol. The controller recognizes ACPI S5, reset ports and KVM system events. An ambiguous shutdown reports `unknown`.

`power_cycle()` requires a halted guest with no active mark. It replaces RAM, CPUs and devices, keeps all attached disks and starts a new boot with a fresh generation ID. Make a checkpoint first if you need to return to the previous boot. After cycling, rewind needs a new mark. The JavaScript equivalents are `waitHalt({data:"reboot\n"})` and `powerCycle()`. For a stuck guest, `power_cycle(force=True)` or `powerCycle({force:true})` cuts power immediately. Pending writes may be lost. Even a poweroff event alone cannot establish that the guest finished its filesystem shutdown.

For other operating system images, import a regular raw disk in whole MiB. The default boot arguments specify `root=/dev/vda rw rootwait`, `console=ttyS0,115200` and `pci=off`. Supply extra Linux boot arguments using `boot_args` or `--boot-args`. A partitioned disk needs the right root argument and a kernel or initramfs with the required drivers. The VMM boots Linux directly. There is no BIOS, UEFI, PCI passthrough or GPU. Windows, arbitrary firmware images, guest VM nesting and live migration to different CPUs have no compatibility guarantee.

Use `Volume.import_qcow2(name, path)` or `./bloodbox volume import NAME PATH --format qcow2` to expand a [standalone disk](cloud.md#disk-exchange) once. A live checkpoint keeps its Linux command line and console for subsequent power cycles. The same kernel profile must still be available.

### Unprivileged system tools

The two development disks include an opt-in service. Pass `port="agent"` to boot it. For a standard Debian or Ubuntu disk use the [NoCloud installer](cloud.md#install-the-guest-service). The service runs inside the existing operating system under BusyBox init or systemd. The VMM exposes one [Virtio serial port](../host/native/port.c) named `org.bloodbox.agent` separately from the terminal. It needs no login, listening network service, host socket, mounted host tree or SSH key.

```sh
./bloodbox system exec alpine-root 'id; cat /proc/1/comm' --fast
./bloodbox system exec ubuntu-root 'printf saved >note' --cpus 2 --save session
./bloodbox system exec ubuntu-root 'cat note' --cpus 2 --snapshot session
```

```python
from bloodbox import System

with System("ubuntu-root", cpus=2, console="hvc0", port="agent") as vm:
    boot_log = vm.wait_agent()
    assert vm.exec("id -u")["stdout"] == "55000\n"
    vm.put("sample", bytes(range(256)) * 4096)
    with vm.popen("cat") as proc:
        with vm.template(storage="file") as template, template.branch() as child:
            pipe = child.attach_process(proc.id)
            assert pipe.communicate(b"branch").stdout == b"branch"
            assert child.get("sample") == bytes(range(256)) * 4096
        assert proc.communicate(b"parent").stdout == b"parent"
```

`wait_agent(timeout_ms=120000)` advances the machine, consumes a bounded boot transcript and waits for the service greeting. It never writes to the terminal or retries a command. An available service can precede the end of cloud-init or a separate console login. Wait for any additional prerequisite explicitly. To also use the fixture operator shell, consume `vm.expect(b"bb# ")` **before** `wait_agent()`.

Use `vm.exec`, `exec_many`, `popen`, file tools or `agent_shell` for the unprivileged user. **`System.shell` is the operator terminal** and can be guest root. JavaScript uses `waitAgent` and `agentShell`. Async Python has the corresponding awaitable methods. Project overlay changes and original-file lookups require a compact workspace. Agent execution can discard old console bytes to keep making progress while a tool runs. Check `vm.info()["console_dropped_bytes"]`. Keep diagnostics that must survive in a guest file.

The [guest service](../guest/service.h) starts as guest root to open the named device and cgroup controls. Before it accepts commands it requires a bound VM generation driver and cgroup v2, verifies the dedicated account and private `/workspace`, drops groups and capabilities, switches to UID and GID 55000 (`bb-agent`) and sets no-new-privileges. The service and agent programs share a guest identity. Do not mix unrelated tenants, trust the greeting as authentication or give model clients the operator console.

### Binary serial I/O

Use `port="raw"` instead for a guest program with its own protocol. Find the entry in `/sys/class/virtio-ports/vport*/name` containing `org.bloodbox.port` and open the matching `/dev/vport*` character device. The device index depends on the other consoles. The application must open and service this port itself. All 256 byte values pass unchanged.

`vm.port_io(data=b"", wait_ms=25, limit=262144, until=None, more_input=False)` accepts up to 256 KiB per direction. It returns `data`, `accepted`, `running`, `connected` and `console_full`. Resend only the unsent suffix. Drain `vm.console()` when the terminal also has pending output and `console_full` is true. `more_input=True` allows an early return after accepting input. A 1–256 byte `until` marker keeps later bytes on the queue. `vm.port_expect(marker, data=...)` handles split markers and longer exchanges. The JavaScript names are `portIO` and `portExpect`. A snapshot includes partly consumed queue entries. The host caller still owns its already-delivered data and outstanding input.

### Console I/O

The default `ttyS0` emulates COM1. `System(root, console="hvc0")` selects a single-port Virtio console. The JavaScript option is `{console:"hvc0"}` and the CLI flag is `--console hvc0`. This mode transfers buffers through two split queues. Both development disks bind their shell to the selected device. Other images need the Virtio MMIO and console drivers and a service on `/dev/hvc0`. A kernel that loads the transport from an initramfs can use the local VT before the Virtio port appears. Check `vm.info()["console"]` after restore.

`vm.console(data=b"", wait_ms=25, limit=16384, until=None, more_input=False)` accepts up to 4096 bytes per call and returns `data`, `accepted` and `running`. Resend only the unaccepted suffix. `until` accepts a 1–256 byte marker or UTF-8 string. A matching read returns through the marker and retains later bytes. Set `more_input=True` to refill the device as soon as space opens. `expect(marker, data=..., timeout_ms=..., max_bytes=...)` handles longer markers, split matches and input chunks automatically. A timeout can occur after some input has reached the guest.

Both devices carry terminal traffic. Linux can echo, transform or intercept bytes. In particular, [the hvc driver](https://github.com/torvalds/linux/blob/v6.18/drivers/tty/hvc/hvc_console.c) on kernels built with `CONFIG_MAGIC_SYSRQ` interprets Ctrl-O as a SysRq prefix even under `stty raw`. Arbitrary binary input can reboot or power off such a guest. The [paired test](../bench/console.py) doubles literal Ctrl-O bytes only for the known Ubuntu kernel and checks the guest digest. For arbitrary payloads prefer the [binary port](#binary-serial-io).

During long COM1 transfers the emulated transmitter periodically lets Linux leave the serial interrupt handler. A checkpoint preserves an in-progress drain and pending output. A saturated UART can take minutes to transfer a MiB. Choose `hvc0` for interactive text and the raw port for bulk data. The [long transfer run](../bench/results/console.json) checked complete round trips on both development systems at one and four vCPUs.

The guest progresses during console calls. `vm.keep_running()` pumps the console between foreground calls. Its runner has `read()` and `dropped_bytes` for bounded background logs. A halted guest can still export its private disk.

## Import a kernel

```sh
./bloodbox kernel list
./bloodbox kernel import custom /path/to/bzImage \
  --module /path/to/overlay.ko --boot-initrd /path/to/initramfs
```

The importer checks the x86-64 Linux boot protocol, version 2.12 or later. Each `--module` supplies a trusted uncompressed module in dependency order for the agent initrd. Only the whole-system boot uses `--boot-initrd`. Pin matching kernel and module versions. Distribution guests need Virtio MMIO block devices, appropriate filesystem support and the guest facilities used by the profile. A whole system needs ACPI and a working serial console. Enable the Linux VM generation ID driver for clone notifications. The supplied Ubuntu profile includes the matching module. See [Linux boot](https://docs.kernel.org/arch/x86/boot.html) and [clone identity](design.md#clocks-and-clone-identity).

## Link two VMs

By default an agent has only guest loopback. A Python `Link` transfers Ethernet frames directly between two VMMs over a private Unix datagram socket pair. Each endpoint can be claimed once. The agent configures `10.77.0.1/30` and `10.77.0.2/30`, the hostname `peer` and MTU 9000. It installs no Internet gateway. A whole system needs its own network configuration.

```python
from bloodbox import Box, Link

with Link() as line, Box("python", memory=256, link=line.left) as server, \
        Box("alpine", link=line.right) as client:
    server.write("answer", "ready")
    with server.start_job(["python", "-m", "http.server", "8080", "--bind", "0.0.0.0"]):
        server.wait_port(8080)
        with server.keep_running():
            result = client.exec("wget -qO- http://peer:8080/answer")
            assert result["ok"] and result["stdout"] == "ready"
```

A running peer has independent state. Rewinding an endpoint cannot undo bytes delivered to the peer. An attached branch defaults to a detached NIC unless given a fresh matching endpoint. Frame queues in the host socket pair are outside individual snapshots. Avoid protocols that assume two live endpoints can be restored from unrelated times. The Docker profile excludes these links.

## Checkpoint a private cluster

Use `make link` and `make dev-images` for this example. The Linux Python `Cluster` API owns its members. Choose the size up front. Add the machines in address order. Each member is a normal `Box` or `System`.

```python
from bloodbox import Cluster

with Cluster(3) as group:
    api = group.add("api", "python", memory=192)
    group.add("client")
    group.add("worker", "ubuntu")
    api.write("status", "original")
    with api.start_job(["python3", "-m", "http.server", "8080"]):
        api.wait_port(8080)
        with group.template() as seed, seed.branch() as branch:
            branch["api"].write("status", "candidate")
            with branch.foreground("client") as client:
                result = client.exec("wget -qO- http://node1:8080/status")
                assert result["ok"] and result["stdout"] == "candidate"
        assert api.read("status") == "original"
```

- Two members get the direct `Link` addresses and `peer`. With 3–32 members, the switch uses `10.77.0.3` through `10.77.0.34` on a private `/24`. Agent guests know `node1` through `node32` in insertion order. Use `group.address("api")` to look up an address by SDK name. There is no host gateway. Use one trust domain per segment. Group members can observe broadcasts.
- `group.system("db", disk, ...)` adds a full operating system. Configure its `eth0` address and prefix in that guest. The standard VM has no agent and may require a console login. The Docker engine profile does not accept a link.
- `with group.foreground("client") as client` advances all the other members while the client issues calls. Switch the foreground to the receiver when reading a reply there. A successful socket write can leave data buffered in the sender's kernel behind an outstanding TCP acknowledgement. Both guests need CPU time until the exchange completes.
- `group.keep_running("api", "db")` advances the selected peers concurrently while a client runs. With no names it advances all members. It yields the runners by name, including serial capture for systems. `group.network()` takes a consistent reading of addresses and queued traffic. The forwarding and drop counts are switch counters. For individual NIC counters, use `vm.info()`.
- `group.mark()`, `group.rewind()` and `group.unmark()` cover all member RAM, virtual disks, device state and packets. `with group.attempt() as scope` rolls back on exit unless `scope.commit()` is followed by a clean exit. Use a single transaction owner. Avoid carrying an unrelated thread's tool call into a checkpoint. Members must be ready, outside local attempts, and free of any conflicting mark. Stop an active terminal first.
- `group.fork()` clones once. `group.template()` returns reusable sealed templates. `seed.trained(callback)` exercises all services on a disposable private cluster, retaining a per-member list of memory pages for later forks. Keep both templates in context managers. Clones have their own network, with the original IP addresses and the captured pending packets. Outputs already sent to a controller or published to storage cannot be rolled back.
- `saved = group.snapshot("example")` publishes one durable local directory. After closing the original controllers, `with ClusterSnapshot("example").branch() as restored` opens it again. Import `ClusterSnapshot` from `bloodbox`. Inspect `saved.info()`, enumerate `ClusterSnapshot.list()` and remove the saved group with `saved.delete()`. The host, kernel and root image compatibility requirements for [single VM snapshots](checkpoints.md) apply to every member.

The CLI can also create a group, run a command on a disposable branch with its peers active, and save the entire result under another name. `--save` publishes only after a successful command.

```sh
./bloodbox cluster create integration --node api alpine --node test ubuntu --setup api 'printf ready >status'
./bloodbox cluster run integration api 'cat status'
./bloodbox cluster run integration test 'printf verified >result' --save accepted
./bloodbox cluster verify accepted
./bloodbox cluster show accepted
./bloodbox cluster delete accepted
./bloodbox cluster delete integration
```

## Run Docker inside the guest

```python
from bloodbox import Box

with Box("docker", docker=True, memory=2048, cpus=4) as vm:
    engine = vm.containers
    image = engine.load("alpine")
    result = engine.run(image, ["sh", "-c", "id -u"], user="1000:1000",
                        memory=96, cpus=1, pids=48, read_only=True)
    assert result["ok"] and result["stdout"].strip() == "1000"
```

Docker runs as guest root. Access to the guest Docker socket gives effective guest-root access. The ordinary agent profile has no such socket. The host Docker socket is never forwarded. The engine is offline. Include dependencies in the guest image before boot.

On Linux, `make containers` builds a separate engine profile. `load("alpine")` and `load("ubuntu")` import the local archives. On Apple silicon, run `make setup` and `make containers`. The [native Docker build](../macos/README.md) includes an arm64 Alpine image. The Mac version of `load` checks for an existing local tag. Build in additional images or use `docker load` in the guest. The Mac engine requires both the `docker` image name and the explicit engine flag.

To open the prepared Mac snapshot, use `Box("docker", docker=True, snapshot=True, checkpoints=True)` in Python or `await Box.open("docker", {docker:true, snapshot:true, checkpoints:true})` in JavaScript. Omit the snapshot option for a fresh VM. Use a separate machine for each trust domain.

Use `engine.build(tag, context=..., dockerfile=..., build_args=...)` for offline builds, `run_many` for bounded parallel waves, and `with engine.start(image, command) as container` for long-lived workloads. Containers support `exec`, `logs`, `inspect`, `stats`, `pause`, `resume`, `restart` and `remove`. The helpers disable pulling and networking, drop all capabilities and set no-new-privileges. Set `user`, `memory`, `cpus`, `pids` and `read_only` explicitly as needed. Optional `workspace="ro"` or `data="rw"` mounts come from the guest. The raw guest CLI has the authority of the daemon.

The Python one-shot helper uses a unique label to clean up its own containers on timeout. A timeout on a raw CLI command or `container.exec` ordinarily ends the client command. A container already started by the engine can keep running. Set `remove_on_timeout=True` on `container.exec` if removing the entire running container is appropriate. A VM snapshot retains the daemon and live containers. Stop application writers before exporting a standalone disk.
