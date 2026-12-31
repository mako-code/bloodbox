# Troubleshooting

<!-- toc -->
- [A VM does not start](#a-vm-does-not-start)
  - [/dev/kvm cannot be opened](#devkvm-cannot-be-opened)
  - [missing or invalid root image in build/](#missing-or-invalid-root-image-in-build)
  - [bloodbox channel closed when you open a snapshot](#bloodbox-channel-closed-when-you-open-a-snapshot)
  - [An option needs another kernel](#an-option-needs-another-kernel)
  - [The host is too old](#the-host-is-too-old)
  - [Starting fails only sometimes on Intel cloud machines](#starting-fails-only-sometimes-on-intel-cloud-machines)
- [A command fails](#a-command-fails)
  - [not found, exit code 127](#not-found-exit-code-127)
  - [No space left on device](#no-space-left-on-device)
  - [The command is very slow or ends with code 137](#the-command-is-very-slow-or-ends-with-code-137)
  - [timed_out is true](#timed_out-is-true)
  - [The output is incomplete](#the-output-is-incomplete)
  - [ToolError: write: No such file or directory](#toolerror-write-no-such-file-or-directory)
- [The network does not work](#the-network-does-not-work)
  - [bad address or Could not resolve host](#bad-address-or-could-not-resolve-host)
  - [An allowed host is refused](#an-allowed-host-is-refused)
  - [A program ignores the proxy](#a-program-ignores-the-proxy)
- [A process does not continue](#a-process-does-not-continue)
  - [A server in the guest does not answer](#a-server-in-the-guest-does-not-answer)
  - [A background process disappears](#a-background-process-disappears)
  - [The clock in the guest is behind](#the-clock-in-the-guest-is-behind)
- [A mark, fork or rollback is refused](#a-mark-fork-or-rollback-is-refused)
- [Get help](#get-help)
<!-- /toc -->

Start with `doctor`. It boots a VM and reports what runs in it:

```sh
./bloodbox doctor alpine
```

When a VM cannot start, the reason is printed on standard error, and your program sees `bloodbox channel closed` at its first call. Look for the message above the Python traceback.

## A VM does not start

### `/dev/kvm` cannot be opened

Your user needs read and write access:

```sh
ls -l /dev/kvm
sudo usermod -aG kvm "$USER"   # then log in again
```

If the file does not exist, turn on virtualization in the firmware, or nested virtualization if the host is itself a VM. Bloodbox needs KVM and has no emulation.

### `missing or invalid root image in build/`

The image is not installed, or its name is misspelled. `./bloodbox images` lists the installed ones. [Developer images](images.md#developer-images) are a separate step.

### `bloodbox channel closed` when you open a snapshot

The snapshot does not exist for this configuration, or its image or kernel has changed since. Memory, CPUs, workspace and volume have to match. `./bloodbox snapshot list` shows all snapshots with their settings, and [`Snapshot.list`](snapshots.md#find-snapshots) opens them with the right ones.

### An option needs another kernel

More than one CPU needs `make smp`, `allow_hosts` and links need `make link`, and volumes need `make storage`. See [optional features](installation.md#optional-features).

### The host is too old

Bloodbox restricts its own process with seccomp and Landlock before a guest runs, and refuses to start without them. Landlock ABI 3 needs Linux 6.2 or later, with Landlock enabled.

### Starting fails only sometimes on Intel cloud machines

Some nested Intel hosts refuse to run a virtual CPU for a moment, mostly with many of them on few host CPUs. We saw it on hosted runners with a Xeon 6975P-C. Bloodbox repeats the attempt until the time limit of the call. Use fewer virtual CPUs or a longer timeout.

## A command fails

### `not found`, exit code 127

The program is not in the image. Alpine has BusyBox instead of the GNU tools and no Bash, Python or Node. Choose another [image](images.md) or [import one](images.md#import-an-image).

### `No space left on device`

The writable layer uses at most half of the guest's memory, which is 32 MiB in a default VM. Increase `memory`, or put large data on a [volume](disks.md).

### The command is very slow or ends with code 137

The guest has too little memory. Code 137 means that it was killed. A guest that is almost full does not fail at once, but loads its programs again and again, and often ends in a timeout. Increase `memory`.

### `timed_out` is true

The default limit is 10 seconds. Set `timeout_ms`, up to 120,000, or use a [background job](processes.md#background-jobs).

### The output is incomplete

Check `stdout_truncated`. The default limit is 16 KiB per stream. Use `limit`, or `capture="tail"` to [see the end](commands.md#limit-the-output).

### `ToolError: write: No such file or directory`

`write` does not create directories. Create them with `vm.exec("mkdir -p src")` or with [`apply`](files.md#create-move-and-remove).

## The network does not work

### `bad address` or `Could not resolve host`

A guest has no network by default. [Allow the hosts](network.md) that it needs. Names are resolved by the proxy, so DNS lookups inside the guest always fail, also for allowed hosts.

### An allowed host is refused

Look at `vm.network_log()`, which shows each decision. Common reasons are a redirect to a second host, such as a download server, a port other than 80 or 443, and an address in a private network.

### A program ignores the proxy

Java and some others do not read `http_proxy`. Set the proxy in the configuration of the program.

## A process does not continue

### A server in the guest does not answer

A Linux VM only runs during a call. Use [`advance` or `keep_running`](processes.md#keep-the-vm-running). A server has to listen on `127.0.0.1` for `vm.http`, and on `0.0.0.0` for a [linked VM](clusters.md).

### A background process disappears

`exec` ends everything it has started. Use a [job](processes.md#background-jobs).

### The clock in the guest is behind

Guest clocks stand still between calls. Pass `clock="wall"` if the guest should see the real time.

## A mark, fork or rollback is refused

Close an open terminal, finish [savepoints](rollback.md#savepoints) before you use `rewind`, and release an existing mark before you set another. A VM with a private link cannot always be rewound on its own. On macOS, open the VM with `checkpoints=True`.

## Get help

If this page does not help, [open an issue](https://github.com/mako-code/bloodbox/issues). Include the version, the host system and processor, the image, the VM's memory and CPUs, and the smallest example that shows the problem. Remove names, paths and credentials, and never attach a snapshot. [Contributing](../CONTRIBUTING.md) has the details.

Report anything that could let a guest reach the host [in private](../SECURITY.md#reporting-a-concern).

<!-- nav -->

---

← [Performance](performance.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Command line reference](cli.md) →

<!-- /nav -->
