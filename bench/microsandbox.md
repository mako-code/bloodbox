# microsandbox benchmark

Measures microsandbox 0.8.7 through its Python SDK on local KVM.

```sh
.tools/bench/bin/python bench/microsandbox_bench.py --boots 10 --calls 100 --image alpine
.tools/bench/bin/python bench/microsandbox_bench.py --boots 10 --calls 100 --image ubuntu
```

Stdout is one JSON object. Progress and errors go to stderr. Any wrong exit code
or output aborts the run with a non-zero status and no JSON. Run one benchmark at
a time. `--memory MIB` changes guest memory, `--no-restore` skips snapshots.

## What is timed

Each sample is wall time in microseconds around the awaited SDK calls
(`perf_counter_ns`). Every VM has 1 vCPU, 64 MiB and a deny-all network policy.

| Key | Samples | Operation |
| --- | --- | --- |
| `cold_us` | boots | `Sandbox.create` through the first `/bin/sh -c 'printf ready'` |
| `snapshot_us` | boots | One full (RAM and disk) snapshot of that fresh VM |
| `restore_us` | boots | `Sandbox.restore` of it through `printf ready` |
| `exec_us` | calls | `/bin/sh -c 'printf ready'` in a running VM |
| `edit_us` | calls | Shell write of `/tmp/agent.txt`, then `cat` |
| `read_us` | calls | `sandbox.fs.read("/tmp/agent.txt")`, no guest shell |
| `agent_us` | boots | Five checked shell calls from workload.py |
| `pss_kib` | one value | PSS of the VM's `msb machine` process, 1 s after ready |

Timing excludes the image pull, teardown and one warm-up call before each warm series.

## Reading the numbers

- "Cold" means a new VM. The image and the host page cache are already warm.
- The script verifies that a resume keeps the guest `boot_id` unchanged.
  The source VM is destroyed first.
- Each snapshot comes from its own VM, because repeated snapshots of one VM build
  on each other.
- microsandbox has no switch to remove the NIC. The guest still has `eth0`, so boot
  includes network setup, but outbound traffic is denied.
- 64 MiB is the requested size. The guest reports about 78 MiB `MemTotal`.
  32 MiB aborts at boot.
- `pss_kib` leaves out the Python SDK process, which must stay alive for the VM.
- Nested KVM can add overhead. Compare only with results from the same host.

## State

The SDK uses `.tools/msb` (`MSB_HOME`) and drops inherited `MSB_*` variables.
The first run pulls the image from Docker Hub. The cache stores absolute
paths, so delete it if the checkout moves. The checkout path must stay short (about
45 characters), because microsandbox puts Unix sockets below `MSB_HOME`.

The harness attempts cleanup on success, failure, Ctrl-C and SIGTERM. After a
`SIGKILL`, use the following commands to check for leftovers.

```sh
MSB_HOME=$PWD/.tools/msb .tools/bench/bin/msb ls
MSB_HOME=$PWD/.tools/msb .tools/bench/bin/msb snapshot ls
```
