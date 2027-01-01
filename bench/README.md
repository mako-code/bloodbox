# Measuring agent sandboxes

[Open the Linux comparison](results/overview.md) for per-image medians, p95, block counts and raw samples. The [manifest](results/matrix.json) records the inputs, host, timing, order and load. Build numbers in the reference results predate the first public tag, v0.1.0. These measurements cover the tested builds and clients on one shared Linux host with nested KVM. Other hosts, workloads, isolation choices and cache states can change the ranking. The [Apple silicon results](../macos/bench/results/README.md) use different hardware and a separate native port.

| What do you want to measure? | Results |
| --- | --- |
| Start a VM, run a repair loop or restore a checkpoint | [Alpine and Ubuntu](results/overview.md) · [microsandbox adapter](microsandbox.md) |
| Run a real toolchain or an agent client | [Python, Node and GCC](results/developer.md) · [MCP requests](results/model-tools.json) · [File handoffs](results/burst-stress.json) |
| Branch a running workload | [Sessions](results/sessions.json) · [Savepoints](results/savepoints.json) · [Cloud templates](results/cloud-templates.json) · [Kernel build](results/selfhost-sealed.json) |
| Check guest behavior under load | [OS stress](../docs/testing.md#guest-os-and-filesystems) · [Docker](results/docker.json) · [Rollback stress](results/savepoint-stress.json) |

The [development archive](history/development) preserves individual experiments, including [file transfers](history/development/artifacts-client.json), [large guests](history/development/large-boot-parallel.json), [RAM allocation](history/development/populate-paired.json), [sealed memory](history/development/sealed-readahead.json) and [multi-vCPU scheduling](history/development/smp-pv.json). These runs use different builds and configurations. Compare each experiment with its own baseline.

## Reproduce the comparison

Use an unprivileged x86-64 Linux account with KVM, rootless user namespaces and the [build dependencies](../docs/installation.md#optional-features). Install `qemu-system-x86`, `bubblewrap`, `crun`, `runc`, `uv`, a recent Rust toolchain for libkrun, `skopeo`, `umoci` and the development tools used by [the build scripts](competitors.sh). The first build fetches pinned tools and images. Allow space for Linux builds, OCI archives and checkpoint files. Run one timed benchmark at a time. The machine used for these tests has XFS with reflinks enabled.

```sh
# Validate and display the checked-in run without launching a VM
python3 bench/report.py --check
python3 bench/report.py

# Build fixtures and measure all twelve local runtimes
make bench-assets
python3 bench/run.py --blocks 4 --boots 20 --calls 200 --results build/local-matrix
python3 bench/report.py --results build/local-matrix --write

# A smaller run with its own results directory
python3 bench/run.py --tools bloodbox firecracker cloud-hypervisor \
  --images alpine ubuntu --blocks 2 --boots 4 --calls 40 --results build/short
```

`make bench` writes to `bench/results` by default. `make report` refreshes the comparison there. Give subsets their own directory to keep the manifest and raw files together. The driver records each block in a temporary directory under `build` and publishes a complete run after checking the results and input hashes. The [report generator](report.py) validates counts, order, tool identities and positive measurements. Current manifests also bind each result file to its SHA-256 digest. The [initial four-tool comparison](history/0.1.0) is archived separately.

[The scheduler](matrix.py) rotates and reverses the order of the runtime and image pairs. Specify a number of blocks that divides both `--boots` and `--calls`. Those counts are totals **per runtime and image**. For 20 launches and 200 calls in four blocks, each block supplies five cold samples, five checked coding loops, 50 executions and 50 write-and-read samples. Warm calls share a session within each block. They are correlated. The tables show pooled medians and nearest-rank p95. The block comparison selects one competing VM per metric using its median across the whole run, then counts blocks where Bloodbox was faster or used less memory. Small samples and background load limit what can be inferred from tail measurements.

## What the timer includes

| Metric | Measurement |
| --- | --- |
| Launch | A new runtime session from locally available assets through the correct `printf ready` result, including the controller or client startup used by that adapter. Builds, downloads and initial image preparation are separate. |
| Shell | One request to a warm VM to run the same command in a fresh `/bin/sh -c` process. |
| Write + cat | One shell writes a short token to `/tmp/agent.txt` and runs `cat`. The client checks the token. |
| Coding loop | [Five independent scripts](workload.py) create a broken program, read it, verify the wrong answer, apply a change with `sed` and verify two corrected answers. The timer spans all five calls. |
| Read | A small direct guest-file read through a supported API or the comparison agent. Reading with a shell is a different operation. |
| Idle PSS | Linux proportional set size of the live VMM process tree after the initial command and a short idle period. Includes charged fractions of shared process mappings. Excludes SDK-client memory, host kernel allocations, inactive daemons and much of the file cache. |
| Save | Time until the runtime reports its live checkpoint complete. Bloodbox uses `durable=False`. Some APIs include pause or teardown. |
| Synced | Total time through file and directory synchronization when the adapter has access to the saved files. Bloodbox uses its default durable save. |
| Restore | Resume the saved machine in a new VMM and complete the first checked shell command. The run verifies a saved token and the same Linux boot ID. |
| Stored | Allocated checkpoint file blocks. Sparse files and shared extents make this different from logical file length and exclusive disk use. |

All times include their client round trip and exclude model inference. Values in the raw files use microseconds and KiB. A missing measurement means the adapter has no comparable result. Avoid treating missing values as zeros. VM configurations request one vCPU and 64 MiB in this comparison. The memory a guest reports can differ from the request. For aggregate memory including kernel charges use the separate [density test](density.py) in a dedicated cgroup. The Bloodbox eight-VM pool and parked controller fields are separate scenarios.

## Runtimes and differences

- **[Bloodbox](run.py)** uses the Python SDK, shared local channel and compact guest. Each launch starts a fresh process without an interpreter pool. Incremental saves, pings and clone memory have their own fields. Rollbacks, trained forks and disposable interpreters have separate benchmarks.

  Save and Synced each measure the first snapshot of a separate VM after the same commands and idle interval. The adapter alternates which runs first within a block and verifies the boot ID and saved token on both restores. Restore, Stored, launch and memory measurements come from the durable trial. The two saves can use different storage methods, so subtracting their times cannot isolate the cost of flushing. Raw rows with `checkpoint_timing="separate"` use this method. Older results, including the v0.1.10 comparison, used the same durable save for both columns.

- **[Firecracker](https://github.com/firecracker-microvm/firecracker/releases/tag/v1.19.0), [Cloud Hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor/releases/tag/v55.0), [QEMU](https://www.qemu.org/) and [libkrun](https://github.com/krunvm/libkrun/releases/tag/v2.0.0)** use a [small comparison agent](firecracker_init.c) and the same SquashFS userspace as Bloodbox. The [adapter](firecracker_bench.py) uses virtio block devices and a persistent vsock or virtio-serial channel. Firecracker, QEMU and [the libkrun launcher](krun.c) use the compact kernel. Cloud Hypervisor uses its PCI-enabled build. The comparison agent supplies a narrower API than a general-purpose sandbox. API or monitor sockets required for lifecycle operations are set up in a separate series so they do not inflate first-command timings.
- **[Live checkpoint adapters](checkpoints.py)** use Firecracker's full snapshot, Cloud Hypervisor's snapshot and copy-on-write resume, and QEMU file migration. Each adapter records the runtime acknowledgement separately from the additional sync work. The libkrun adapter covers launch, command and memory measurements.
- **[microsandbox](microsandbox.md)** uses the Python SDK, its bundled kernel, cached Docker Hub images `alpine:3.25` and `ubuntu:24.04`, and a deny-all network policy. Its startup includes NIC setup. These images match release families and may differ in contents. Its full snapshot includes memory and storage. The SDK provides no separately timed file-sync step here.
- **[BoxLite](https://pypi.org/project/boxlite/0.19.0/) and [SmolVM](https://github.com/smol-machines/smolvm/releases/tag/v1.47.1)** boot their own kernels from [locally packaged images](agent_image.py). [The adapters](agent_vms.py) prepare one sandbox outside measured launches in each block. BoxLite uses its Python SDK with networking disabled. Its PSS includes the supervisors and the actual VMM. The disk-only save and restart check the original token and a **different** boot ID. SmolVM uses branchable machines, a new CLI process for cold execution, and an established interactive stream for warm calls. That stream launches a fresh shell per command. CLI calls and stream setup are timed separately. Pause removes the running VMM. Resume must return a different VMM process with the original guest state.
- **[Bubblewrap](https://github.com/containers/bubblewrap), [crun](https://github.com/containers/crun), [runc](https://github.com/opencontainers/runc) and [gVisor](https://gvisor.dev/docs/user_guide/rootless/)** use rootless namespaces or a userspace kernel, an extracted read-only root and private temporary storage. The persistent command channel launches a fresh shell for each request. These adapters do not enforce the same hardware CPU and memory envelope as the VMs. The results appear separately. A performance table establishes no equivalence between isolation mechanisms.

## Developer workloads

The [checked results](results/developer.md) include all measured starts, warm commands, complete repair loops, memory, teardown and p95s. The [raw observations](results/developer.json) include artifact fingerprints and each block's execution order.

```sh
make task-assets
python3 bench/dev_tasks.py --blocks 4 --boots 12 --calls 5 --output build/developer.json
python3 bench/dev_tasks.py --report --output build/developer.json
python3 bench/developer_report.py --input build/developer.json --write
```

[The developer comparison](dev_tasks.py) uses Python, Node.js and GCC. For each language, [the image builder](task_image.sh) normalizes one filesystem tree for the runtime adapters. Bloodbox also runs a separate EROFS DAX configuration. Guests check the selected executable's SHA-256 against every other sample for that language. The data also record the kernel and user ID. All VMs request one vCPU and 256 MiB by default.

[Each workload](task_workload.py) creates and executes a deterministic program, verifies its deliberately wrong result and source hash, edits the source and checks two corrected results. The C workload compiles before the initial test and again after the edit. The driver checks every result against an independently computed value. The cold clock covers a fresh session through the first checked program output. The remaining repair steps are verified. Each measured warm loop repeats all five steps with a new input. The first step also has its own timing. Memory here is measured **after** the loops. Every block includes an additional uncounted preparation boot, stored separately in the raw data. CLI-based runtimes can use a different client path for warm calls. [The adapters](task_runtime.py) record teardown time separately.

### First-program memory preparation

Run `python3 bench/launch.py --modes small --rounds 12 --baseline previous/bloodbox` with a trusted previous build in `build/previous/bloodbox`. The [paired run](history/development/launch-small.json) alternates two VMMs against the same kernel, initrd, filesystems and controller on the same host. It checks every command, peak RSS, PSS after first use and after the next repair, and the hint counters. In this forced small-page test, large first commands benefited while using more peak memory. A short Alpine or Ubuntu command triggered no additional scanning. Host fragmentation, page policy and KVM support matter. Do not mix these measurements with the default-policy developer workload.

### First coding loop

Run `python3 bench/launch.py --first-loop --modes auto --rounds 40 --baseline previous/bloodbox` to compare fresh 64 MiB Alpine and Ubuntu VMs. Each build prepares its own saved boot state outside the timer and replaces it every four rounds to sample different guest memory layouts. The benchmark uses temporary directories under `build/` and leaves existing boot files alone.

In `bench/results/first-loop.json`, `first_us` covers launch through `printf ready`. Then `first_loop_us` and `warm_us` time the first and second [five-command repairs](workload.py). The benchmark checks each result and records PSS after readiness and after each loop. The [runtime comparison](results/overview.md) skips the first loop when measuring warm calls.

To interleave Cloud Hypervisor on the same host, run the following commands. Add `--baseline previous/bloodbox` to include an earlier Bloodbox build in each round.

```sh
make all build/vmlinux-pci .tools/ch/v55.0
python3 bench/launch.py --first-loop --cloud-hypervisor --rounds 40 --output build/first-loop-ch.json
```

Both runtimes use one vCPU, 64 MiB, the same SquashFS image and the same ten checked shell commands after `printf ready`. Bloodbox selects pages automatically, copies its saved boot state and uses the Python SDK. Cloud Hypervisor uses its default memory settings, boots the PCI kernel and runs the [comparison agent](firecracker_init.c) over vsock. Compare the loop times separately from launch. Each PSS reading covers the VMM process alone.

## Mixed requests

`python3 bench/steps.py --rounds 128 --compare-encoding --stock` checks file updates, a six-step repair and a resident shell workflow. With shared transport, it compares individual calls, host `batch`, `run_steps` and the same grouped request with compact frames disabled. Use `--mode direct` or `--mode atomic` to isolate the cost of rollback and `--transport pipe` without `--compare-encoding` for JSON Lines. Each case changes the files, validates the outputs, varies call order and records elapsed time, CPU and vCPU I/O exits. An individual atomic attempt uses the public mark. The guest group takes its own internal mark. Other exits can still occur during a command.

## MCP and context size

`python3 bench/model_tools.py --rounds 64 --boots 6` starts real MCP servers, verifies JSON-RPC IDs, compares eight separate file reads with a single grouped read and checks five atomic commands. It also checks that a request omitted by `--tools` is refused. The [pilot](history/development/model-pilot.json) records the total bytes in one `tools/list` reply, including the final newline. The full set was 18,215 bytes, eight selected editing tools 5,461 and four inspection tools 2,564. Actual context usage depends on the client and tokenizer.

The mixed plan profile exposes `write`, `read`, `exec` and `run_steps`. It checks a write, a command that creates a second file, and a read. The separate calls have no rollback point. The grouped MCP tool always pays for one. The benchmark includes request and reply bytes for both.

## Full systems

`make serial` measures early marker detection against waiting for each COM1 polling slice. `make console-bench` compares COM1, hvc0 and a non-terminal Virtio port in independent guests with the same base disk. It alternates request order, checks each sequence number, verifies a guest SHA-256 digest and compares every byte on the return path. Use `CONSOLE_ARGS="--bytes 65537 --streams 1 --rounds 20"` for a shorter run. A 1 MiB COM1 upload can take over a minute on nested virtualization. See the [earlier failures](history/development/console-issues.json), [paired terminal tests](history/development/console-tty-hvc.json) and [raw port pilot](history/development/console-raw-pilot.json).

`make system-tools` exercises the separate unprivileged service under the distribution's own init. The [full run](results/system-tools.json) also includes the two cloud images. To repeat it, run `make cloud-images` then `make system-tools SYSTEM_TOOL_ARGS="--images alpine ubuntu debian13-cloud ubuntu2404-cloud --calls 64 --rounds 6 --cpus 1 4"`. The run verifies a single call, five fresh processes per burst, a 2 MiB plus 3 byte binary file, a timeout and a partly read pipe. Each configuration performs six rewinds, six file-backed branches, a durable named save, independent restore and power cycle. Each cloud case also tests a SQLite WAL transaction, read isolation and post-restart integrity. Startup and durable save are single observations per configuration. Only repeated stages support percentile comparisons.

`make cloud` boots the distribution [cloud disks](../docs/cloud.md) and tests live transaction recovery and offline filesystem integrity. `make cloud-templates` pairs sealed and file-backed state on the same paused machine. It measures capture, training and first result separately. These runs include a distribution kernel and a full userspace. Keep their timings separate from agent guests.

## Checkpointed Python

Run `make bench-branch BRANCH_ARGS="--rounds 50 --compat"` for the separate [live Python fork comparison](branch.py). Both fixtures run one vCPU with 128 MiB. The runner checks the numeric answer for each input. Compare fork through output, setup, CLI time and one-time preparation separately. A warm template can improve repeated calls while increasing preparation cost.

The [pinned Zeroboot revision](https://github.com/zerobootdev/zeroboot/tree/d97720e32e320d37b04e268fdfb53bbaf8a8366f) failed to detect the Firecracker VM-state layout on this nested AMD host. The unmodified result is retained in [the raw record](results/branch.json). The optional [compatibility build](competitors.sh) adjusts the IOAPIC offset for this machine. The reference guest also uses `noxsaves`. This is a modified comparison, and the reported execution interval excludes CLI startup and loading the snapshot. The fork algorithm is unchanged. Check the recorded client and preparation times before interpreting the result.

For real guest operating systems, CPU state, storage integrity, sustained load, language servers, Docker and distributed services, see [the workload verification guide](../docs/testing.md).
