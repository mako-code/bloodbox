# Verification on real machines

<!-- toc -->
- [Start with the small suite](#start-with-the-small-suite)
- [Guest TCP and nested rollback](#guest-tcp-and-nested-rollback)
- [JavaScript transports](#javascript-transports)
- [Python startup](#python-startup)
- [Full distributions and console I/O](#full-distributions-and-console-io)
- [Reproduce the workload tests](#reproduce-the-workload-tests)
  - [Guest OS and filesystems](#guest-os-and-filesystems)
  - [Live state, clocks and capacity](#live-state-clocks-and-capacity)
  - [Databases, web services and private links](#databases-web-services-and-private-links)
  - [Docker and developer tools](#docker-and-developer-tools)
  - [Compile a Linux kernel inside Bloodbox](#compile-a-linux-kernel-inside-bloodbox)
- [Interpret the evidence](#interpret-the-evidence)
<!-- /toc -->

The [comparison harness](../bench/README.md) measures other runtimes on the same host. The tests below check what actually executed inside Bloodbox. A fast exit without the expected data, guest identity or device state is a failure.

## Start with the small suite

Use the [Linux installation](installation.md). Run as an unprivileged user with access to hardware virtualization. Build profiles before invoking individual test modules.

```sh
make test
./bloodbox doctor ubuntu
PYTHONPATH=tests python3 -m unittest -v test_box test_channel test_capture
```

`make test` discovers the installed profiles. Optional fixtures that are absent can result in skipped tests. `make verify` builds the [extended profiles](installation.md#optional-features) and enables the large configurations. It checks the Blood package and native C, validates generated ACPI tables, type-checks TypeScript, runs JavaScript on Node and on Bun when installed, then runs the Python integration suite. Verify the summaries for each runtime and read every skip.

For a quicker loop, `make fast-test` builds, lints and runs the same Python and JavaScript tests on up to eight private copies of the tree. The copies need a file system with reflinks, such as XFS or Btrfs. Select suites and tests with `TEST_ARGS`, or call the runner directly.

```sh
make fast-test
python3 scripts/test.py test_egress savepoint
make fuzz FUZZ_CASES=1000000 FUZZ_SEED=7
```

`make fuzz` needs no KVM. It feeds hostile input to the device emulation, the agent port and the request scanner under AddressSanitizer and UndefinedBehaviorSanitizer. The [harness](../tests/fuzz.c) also has a libFuzzer entry point.

`make asan` and `make ubsan` run the VM tests with a controller whose Blood and C code checks every memory access or looks for undefined behavior. An error ends the VM with a report. They need the Clang runtime libraries, for example `libclang-rt-21-dev` for Clang 21. Leaks are not reported, because the seccomp policy denies the system call behind that check. The guest agent and the guest kernel are not covered.

```sh
df -h . /
free -h
JOBS=8 make verify
```

For the Apple silicon backend, run `make setup` and `make test` on macOS. The [native port](../macos/README.md) documents the entitlement, architecture and separate benchmark data. Linux KVM results and Apple Silicon results describe different machines.

Run `make dev-images` followed by `BLOODBOX_TEST_LARGE=1 make test` on macOS to include Python and Node cells in the shared tests. The [mixed-step test](../macos/bench/results/steps-stress-0.8.0.json) compares groups with separate executions in another VM. The [interpreter test](../macos/bench/results/cells-stress-0.9.0.json) checks resident variables, rollback, restored branches and forced shutdowns. The [cell timings](../macos/bench/results/cells-0.9.0.json) separate the first interpreter launch from later evaluations.

The [native terminal checks](../macos/bench/results/terminal-stress-0.10.0.json) cover live terminal branches, queued input and rollback. [Response times](../macos/bench/results/terminal-0.10.0.json) include a byte sent to a running process and the reply. The shared tests also exercise quitting while accepting a shell cell and redirecting all standard descriptors before reopening `/dev/tty`.

The [native guest TCP tests](../macos/bench/results/loopback-stress-0.11.0.json) exercise connections, unread data, branch and rewind, and termination on an M5 Max. [Timings](../macos/bench/results/loopback-0.11.0.json) apply to guest loopback.

## Guest TCP and nested rollback

```sh
make loopback-bench LOOPBACK_ARGS='--rounds 12 --calls 24 --cpus 1 4 --mib 4'
make savepoints-bench SAVEPOINTS_ARGS='--mib 1 32 64 --rounds 6'
make volume-levels VOLUME_LEVELS_ARGS='--mib 4 32 --rounds 4'
make savepoint-stress SAVEPOINT_STRESS_ARGS='--operations 600 --mib 8 --cpus 1 4'
make sessions-bench SESSIONS_ARGS='--rounds 4 --sizes 1 4 --tasks 16'
```

The [interactive repair test](../bench/sessions.py) reads an incorrect file, runs it in a resident interpreter, chooses an edit from the result and checks the fix. Each checkout must start from the original interpreter and file. The [raw samples](../bench/results/sessions.json) separate latency from throughput including preparation, reset and shutdown. Shell, Python and Node workloads use the same one or four worker budgets in each mode. All attempts in a pool share one trust domain.

The [Apple silicon savepoint run](../macos/bench/results/savepoints-stress-0.13.0.json) checks randomly nested branches against a separate model. The [Mac memory measurements](../macos/bench/results/levels-0.12.0-0.13.0.json) include costs for the first write, rollback and release. [Export checks](../macos/tests/test_exports.py) inspect new snapshot and template files for discarded versions. The Linux [page sharing study](../bench/history/development/savepoints-shared.json) compares one-byte edits with full rewrites. A [separate experiment](../bench/history/development/savepoints-log-pilot.json) recorded intervening edits as well as rollbacks. Repeatedly protecting pages increased the cost of switching to full rewrites, so Bloodbox keeps the cumulative write log.

The Linux [sealed-RAM run](../bench/results/savepoint-sealed.json) exercises nested rollbacks on three different machines. One still uses writable shared memory, another has switched to a private view of the seal, and the third is a new branch. Each is tested with the compact and Ubuntu kernels at one and four vCPUs.

## JavaScript transports

```sh
make node-templates
node bench/js_channel.mjs --rounds 8 --calls 1024 --output build/js-node.json
bun bench/js_channel.mjs --rounds 8 --calls 1024 --output build/js-bun.json
node bench/js_sessions.mjs --rounds 4 --tasks 64 --sizes 1,4,16 --output build/js-sessions-node.json
bun bench/js_sessions.mjs --rounds 4 --tasks 64 --sizes 1,4,16 --output build/js-sessions-bun.json
```

[The driver](../bench/js_channel.mjs) rotates the order of pipe, shared, polling and guest burst modes. It checks every result and stores individual timings, per-group CPU time in both processes, resident VMM memory and host load. A mixed request is three successive calls. Each batch contains 32 file operations. A binary round trip transfers 256 KiB in each direction. Count work at the API boundary when comparing modes.

[The session test](../bench/js_sessions.mjs) compares ordinary branches, trained branches and reusable workers over both transports. It verifies the file and interpreter state on each repair, checks worker process exit and rejects three stale operations per lease. A separate phase holds all spare capacity, cancels a waiting request and interrupts an active command. The replacement worker must have a new PID and pass the same repair. `inclusive_per_s` includes training, preparation and shutdown. Individual latencies exclude the PSS sample. Run `make dev-images python-ready` to prepare the Python and Node guests.

[Loopback](../bench/loopback.py) checks a guest Python server on 127.0.0.1. It times a one-byte echo, two writes in each direction, a one-shot connection and bulk traffic. For a paired run, save an earlier trusted guest initrd under `build/` and pass its filename with `--baseline-initrd`. [The paired data](../bench/history/development/tcp-split.json) includes raw calls and per-VM medians in alternating order. Ordinary echo and split writes behave differently. The guest requests immediate transmission and prompt acknowledgements for the agent socket. The server uses its default options.

[The memory benchmark](../bench/savepoints.py) holds a Python interpreter at 16 rollback levels. It compares the full guest heap against a host-side model at the leaf and after each undo. `edit`, `mixed` and `rewrite` start with a repeated byte. `field` and `scatter` change one byte per page in a varied heap, either at a fixed offset or at a different offset each round. `unique` replaces every page with fresh pseudorandom data. `--allocator` captures host memory availability and pressure before each save. `--baseline` accepts the filename of an earlier trusted executable under `build/` that supports savepoints.

[The disk benchmark](../bench/volume_levels.py) changes a single block, scattered blocks or a complete ext4 file with a sync at each step. It verifies SHA-256 through direct I/O at the leaf and after every rollback. Both benchmarks time the edits as well as the save and rollback operations. Process PSS growth includes the live guest. A filesystem can also allocate blocks outside that measurement.

The [first disk comparison](../bench/history/development/volume-levels-pilot.json) isolates range sharing by keeping the RAM implementation constant. The [RAM piece experiment](../bench/history/development/savepoints-piece-size.json) varies the granularity of changed bytes. The [worker experiment](../bench/history/development/savepoints-parallel.json) compares filling large copies on one thread and up to four stopped vCPU workers. These are development measurements with varying host load.

[The randomized test](../bench/savepoint_stress.py) tracks a file, an interpreter variable and both ends of each guest heap page against an independent host model. Periodically it checks a checksum over every byte. It mixes release, rollback, nested trials, incorrect tickets and independent forks. Each run also checks the original public mark and the controller's descriptor count. `--seed` controls the sequence. Use the same seed and machine matrix to reproduce a failure.

The [42-configuration run](../bench/results/savepoint-stress.json) used 1, 4 and 16 vCPUs on the compact and Ubuntu kernels. All 42,000 actions passed, including 1,722 full heap checks and 1,256 branches. The [memory comparison](../bench/results/savepoints.json) used six rounds per setting and 2,448 whole-heap checks. The [disk comparison](../bench/results/volume-levels.json) used four rounds and 1,728 whole-file checks. These compare two builds of Bloodbox. Each record contains executable hashes. The medians describe this host and include no guarantee of identical speed under load.

For a 32 MiB heap and 16 levels, changing one field per page grew controller PSS by 42.5 MiB, down from 523.9 MiB. Replacing the whole heap with unrelated pseudorandom data still used 526.7 MiB and took longer to roll back. With file-backed ext4 the median time for 16 complete 32 MiB rewrites and checkpoints rose from 19.42 to 20.53 seconds. Guest commands accounted for 20.00 seconds of the latter. The per-round raw samples include file sync. Verification time is excluded.

```sh
python3 bench/savepoint_stress.py --stock --origins fresh template seedable sealed-source sealed-branch --cpus 1 4 16 --mib 20 --operations 1000
python3 bench/savepoints.py --mib 4 32 --levels 16 --rounds 6 --allocator --baseline bloodbox-old
python3 bench/volume_levels.py --mib 4 32 --levels 16 --rounds 4 --baseline bloodbox-old
```

The paired commands require the earlier executable as `build/bloodbox-old`. Omit `--baseline bloodbox-old` to measure the current build alone.

## Python startup

```sh
make python-ready-direct
BLOODBOX_TEST_LARGE=1 PYTHONPATH=tests python3 -m unittest -v test_python_ready
make python-start PYTHON_START_ARGS="--rounds 20"
```

The official Python image has no compiled standard library. Its files are read-only for a guest, so each process would compile every module it imports again. `make dev-images` therefore adds checked-hash bytecode to `python` and keeps the official image as `python-plain`. The [builder](../scripts/python-ready.py) compiles inside the pinned CPython 3.13 guest and leaves all sources in place. The tests compare the original files and metadata, exercise a source change of the same size and timestamp, and fork a live interpreter. `python-ready` and `python-ready-dax` are earlier names for the same files.

The [startup benchmark](../bench/cell_start.py) rotates compressed and direct images. Pass `--images python-plain python` to compare the official one. Each sample opens a new VM, pings it, evaluates a correct cell, records a first exception, forks an evaluation and checks the surviving interpreter. The last measurement runs a fresh Python process importing JSON in the same VM. VM startup, the two initial evaluations and the remaining work have separate timers. `first_and_exception_us` excludes the intervening PSS read. The [cross-runtime developer comparison](../bench/results/developer.md) used the original unprepared interpreter.

On a Mac with `make dev-images` prepared, run `python3 macos/tests/sdk_processes.py` and `node --test macos/tests/sdk_processes.mjs` from the repository root. These exercise the shared clients against the native guest. The Python language server test uses a small protocol fixture. The [randomized process test](../macos/bench/results/process-stress-0.6.0.json) records the separate native stress results.

For mixed-step execution run `python3 -m unittest -v tests.test_steps tests.test_step_frames tests.test_system_agent` on Linux. Checks include JSON and compact request parity, prevalidation, binary stdin and file reads, timeout recovery, nested rollback, existing pipes, interpreter state and restricted MCP catalogs. [The benchmark](../bench/steps.py) interleaves separate calls, the host pipeline and the single guest request.

The [native template test](../macos/bench/results/template-stress-0.7.0.json) exercises Mac branches, nested checkpoints, trials, abrupt controller exits and cleanup. It is separate from the [template latency and footprint benchmark](../macos/bench/results/templates-0.7.0.json). Template setup, branch startup and full fork latency cover different amounts of work.

## Full distributions and console I/O

`make systems` builds two development images with a root shell. `make cloud-images` prepares separate distribution cloud disks with pinned boot files. [The disk guide](cloud.md) describes the build and its trust assumptions. Run `make cloud-images CLOUD_IMAGE_ARGS=--offline` to require the verified local cache. The cloud tests run a bounded service on a private NoCloud image.

```sh
make cloud-images
python3 bench/cloud.py --cpus 1 4 --rounds 3
python3 bench/cloud.py --cpus 1 4 --console hvc0 --rounds 3 --output build/cloud-hvc.json
python3 bench/cloud_templates.py --console hvc0 --rounds 6
python3 bench/serial.py --rounds 40
python3 bench/console.py --bytes 65537 --streams 2
python3 bench/system_tools.py --images alpine ubuntu debian13-cloud ubuntu2404-cloud --cpus 1 4
```

[The COM1 run](../bench/results/cloud.json) checks both kernels with 1 and 4 vCPUs. [The Virtio run](../bench/history/development/cloud-hvc-first.json) covers both with 4 vCPUs. Each boots from a partitioned distribution disk, waits for cloud-init, verifies systemd, opens a SQLite transaction in WAL mode, rewinds, forks and restores from a named checkpoint. It checks writes and rollbacks against expected row digests, commits, reboots, verifies the rows again and powers off cleanly. A separate VM runs `e2fsck -fn` on the unmounted root partition and checks that the database persisted without an outstanding WAL.

The [console tests](../tests/test_system.py) pause midway through an output descriptor. A rewind, file-backed template and named snapshot must return the exact remaining bytes. The [binary benchmark](../bench/console.py) uses a deterministic random stream and a guest digest. It accounts for the [Linux hvc control sequence](systems.md#use-the-console). These are end-to-end console timings, including the terminal and the guest utilities.

The [system tools run](../bench/system_tools.py) opens a separate Virtio port. It checks the unprivileged user, groups, capabilities, VM generation driver and init on every image. It compares a large file byte-for-byte, times single and grouped commands and verifies that a timed-out process tree leaves an independent pipe alive. Rewind, template branches and a durable restore after parent exit must each return the exact unread output. On the cloud images it also checks cloud-init and D-Bus, branches an active SQLite WAL transaction, tests visibility from a second connection and checks committed rows and database integrity after a forced restart following `sync`. The development images use clean ACPI poweroff. These results have different startup requirements from the compact-agent comparison.

## Reproduce the workload tests

These are manual, resource-intensive runs. Build the extended fixtures once first. Use a controller-specific host cgroup and disk budget. Keep the host otherwise idle for latency comparisons. A successful smoke test does not imply completion of a long stress run.

### Guest OS and filesystems

```sh
python3 bench/stress.py --seconds 30 --cycles 8 --soak 25000 --branches 128 \
  --ext4-mib 512 --cpus 1 4 8 16 32 --output build/os-compact.json
python3 bench/stress.py --kernel ubuntu --seconds 30 --cycles 8 --soak 25000 \
  --branches 128 --ext4-mib 512 --cpus 1 4 8 16 32 --output build/os-ubuntu.json
```

[The stress harness](../bench/stress.py) runs Ubuntu tooling inside VMs. It checks stress-ng worker counts and runtimes, CPU and scheduler work, virtual memory, process and IPC activity, sysbench, SQLite transactions, fio I/O, direct ext4 writes and checksums after publishing a disk. It samples `oom_kill` to catch guest deaths even when a parent exits successfully. A soak iteration covers four tool calls. The named `--seconds` value applies to each timed group.

The [compact kernel](../bench/results/os-compact.json) and [Ubuntu kernel](../bench/results/os-ubuntu.json) completed 97 stages each across 1, 4, 8, 16 and 32 vCPUs. Each run ended with 128 simultaneous branches, a unique guest UUID and successful rewind for every branch, and a 100,000-call soak. Those records include the tested build hashes. The [longer soak](../bench/history/development/endurance1.json) exercised one million calls on an earlier build.

Two historical failures shaped these checks.

- **Kernel stack churn.** A compact kernel could lose processes under rapid clone/exit activity. [Paired kernel tests](../bench/results/thread-stacks.json) record the failures and configuration changes. The compact builds now require virtual kernel stacks and the tests check the kernel OOM counter.
- **Timed socket-pair teardown.** An [early stress-ng run](../bench/results/ipc-first.json) logged a connection reset while reporting success. The [diagnostic](../bench/ipc_diagnostic.py) reproduced intermittent failures on both Bloodbox kernel profiles and Firecracker. See the [concurrent](../bench/results/ipc-diagnostic.json) and [serial](../bench/results/ipc-serial.json) runs. The [upstream writer loop](https://github.com/ColinIanKing/stress-ng/blob/V0.20.01/stress-sockpair.c#L207-L320) makes a timing race at shutdown plausible. The cause remains unproven. Current tests require exact completion of a fixed-operation socket-pair test plus an independent timed stream that verifies every byte before clean shutdown. The other IPC workers still run to a time limit.

### Live state, clocks and capacity

The [writer trial](../bench/freeze.py) freezes a process with a live child and forks the VM. It verifies progress after thaw, restores the paused job by rewind and checks that no write reached the parent. Run `python3 bench/freeze.py --rounds 128`. The [first run](../bench/history/development/writer-thaw.json) had three 4-vCPU Ubuntu branches with no visible write during a 75 ms advance. All three made progress during the next 25 ms advance. The parent progressed on its first advance in all 512 pairs. The probe records these delays separately from the success of the rollback.

`python3 bench/pages.py --stock --rounds 12` exercises the compact and Ubuntu kernels under the automatic and explicit 4 KiB page policies. It records startup, the first checked answer, CPU, peak RSS, PSS and the host allocator counters for each trial. The [small-page experiment](../bench/history/development/small-page-boot.json) forced 4 KiB pages for both builds and alternated their order over 12 pairs at each of five memory sizes. The compact change prepared a larger boot range. The distribution kernel also prefetched its observed working set and reclaimed verified zeroes at readiness. Peak RSS increased during startup. The measured PSS after the first command fell on the distribution kernel.

`make power` tests guest-requested reset and ACPI poweroff on the Alpine and Ubuntu root disks, both disk write modes and one and four vCPUs. Each iteration appends to two files without an explicit sync. After the guest shuts down, the next boot verifies both hashes, a fresh boot ID, a new generation ID and an empty volatile directory. A separate Ubuntu VM checks both published disks with `e2fsck -fn` before mounting them read-only with journal replay disabled. [The first full run](../bench/history/development/power-1.json) covers 32 cycles and 16 offline disk checks.

```sh
python3 bench/cpu_state.py --cpus 1 2 4 8 12 16 24 32 --workers 1 2 \
  --kernels fast ubuntu --rounds 8 --checks 4 --output build/cpu-state.json
make smp-bench SMP_ARGS='--cpus 1 2 4 8 16 32 --rounds 8 --loops 256 --output build/smp.json'
python3 bench/suspend.py --rounds 8 --longer 2000 --output build/suspend.json
python3 bench/capacity.py --allocated-mib 4096 --prefetch --output build/capacity.json
```

- [Pinned guest threads](../bench/guest_state.S) hold distinguishable register values across pause, mark, rewind, named restore and a new KVM fork. The [worker program](../bench/guest_state.c) verifies general-purpose, floating-point, control and supported vector state, thread-local data, CPU affinity, TSC and clock progress. The reported vector width reflects the CPU actually tested.
- [Suspension tests](../bench/suspend.py) exercise a saturated guest across real host idle gaps. Results separate the opt-in wall clock from the default active clock.
- [Capacity tests](../bench/capacity.py) separate configured RAM from memory actually populated. The command above configures 64 GiB and 32 vCPUs. A live Python process fills 4 GiB, changes markers at both ends of each MiB and hashes the entire mapping in multiple timelines. The host generates expected bytes independently. The same test exercises sparse 128 GiB drives, including direct I/O near the last sector, a private layer in each storage mode and an ext4 handoff to Ubuntu. It does not write every sector of a 128 GiB disk.
- [An early cold-restore failure](../bench/history/development/capacity-before.json) includes a watchdog stop and a separate worker shutdown failure under pressure. Guest symbol mapping identified a free-page reporting cycle with local interrupts disabled during a watchdog stop. Large machines now opt into automatic reporting explicitly. The [on-demand rerun](../bench/history/development/capacity-demand-fixed.json) preserves the actual poll timings and full-memory checksum results. A separate [prefetch run](../bench/history/development/capacity-prefetch.json) records the costs of preparing translations. The original worker exit had no per-thread trace, so the exact cause of that instance is unknown.

### Databases, web services and private links

```sh
python3 bench/services.py --clients 12 --transactions 3000 --keys 65536 \
  --requests 4096 --branches 12 --training 16 --output build/services-compact.json
python3 bench/services.py --kernel ubuntu --clients 12 --transactions 3000 \
  --keys 65536 --requests 4096 --branches 12 --training 16 --output build/services-ubuntu.json
python3 bench/network.py --rounds 5 --mib 768 --echo 500 --output build/network.json
make cluster CLUSTER_ARGS="--rounds 12 --requests 64 --output build/services-group.json"
python3 bench/cluster.py --kernel ubuntu --rounds 12 --requests 64 --output build/services-group-ubuntu.json
python3 bench/fanout.py --disk --sizes 2 8 16 32 --rounds 3 --output build/fanout.json
python3 bench/fanout.py --kernel ubuntu --disk --sizes 2 8 16 32 --rounds 3 --output build/fanout-ubuntu.json
```

[The service tests](../bench/services.py) initialize PostgreSQL with durability settings, reconcile pgbench ledgers and verify data pages after shutdown and export. They hold an uncommitted transaction across a checkpoint, commit on one timeline and roll back on another. Redis tests verify binary values, MULTI/EXEC state, saved data and reboot. Nginx serves checked HTTP responses before and after branch-local edits. Guest-only services receive no public ingress. The database uses local trust authentication for these disposable, isolated fixtures.

[The network workload](../bench/network.py) sends numbered data with SHA-256 verification in each direction and checks TCP and UDP responses between two independent guests. Earlier [frame loss](../bench/history/development/net-drop.json) and [bounded backpressure](../bench/history/development/net-backpressure.json) runs are preserved separately.

The [switch test](../bench/fanout.py) verifies every directed member pair and checks payloads, duplicate delivery and source addresses. The [interrupt-routing experiment](../bench/history/development/irq-routing.json) compares legacy PIC and I/O APIC delivery on single-vCPU guests. It records eight blocks per kernel and mode, each with 320 measured echoes per protocol. For end-to-end TCP tests both VMs must run until the receiving application consumes the bytes. A successful sender write can still require processing an acknowledgement in the guest.

The [four-VM test](../bench/cluster.py) sends an HTTP POST from a Python client through nginx to a Python service. The checkpoint captures the Redis increment after the service sends it and before Redis receives it. After each rewind or branch, the old HTTP connection must yield the correct result, all three connection port numbers must match, and each later increment must agree with an independent Redis query. The harness disables HTTP retries and checks for dropped frames. It records the additional setup cost for a trained group separately. [Cluster tests](../tests/test_cluster.py) also cover non-retransmitted UDP, switch backpressure, a partially delivered broadcast, interrupted saves, concurrent publication and a whole-system guest.

### Docker and developer tools

```sh
python3 bench/docker_stress.py --containers 512 --branches 16 --cycles 16 \
  --cpus 8 --concurrency 8 --output build/docker-stress.json
python3 bench/language.py --stock --output build/language.json
```

[The Docker workload](../bench/docker_stress.py) builds and updates a multi-stage image inside the guest, launches containers in waves, verifies per-container limits and checks the contents of a shared guest data volume. A captured machine contains live Alpine and Ubuntu containers. The test pauses, deletes, rewinds, forks and restarts workloads, then verifies exported data from a separate guest.

[The IDE workload](../bench/language.py) starts Go and TypeScript language servers, opens multi-file projects, queries definitions and diagnostics, changes an unsaved buffer and checks the original diagnostics after rollback. Completion of a correct exchange and clean protocol shutdown are recorded separately. TypeScript 7.1.2 has exhibited a nonzero exit during a standard shutdown, also reported in [Microsoft's tracker](https://github.com/microsoft/TypeScript/issues/64742). The driver records the observed result.

The [recorded Docker run](../bench/results/docker.json) used Docker 29.10.2 with `overlay2` in an eight-vCPU Linux 6.18.71 guest with 3 GiB of RAM. The harness verified 64 waves of eight containers, 16 live rewinds and 16 branches. It exercised two live containers at each checkpoint. The final disk checks were made in fresh guests.

### Compile a Linux kernel inside Bloodbox

```sh
make selfhost SELFHOST_ARGS='--cpus 12 --jobs 12 --memory 12288 --fork-at 600 --write-mib 8192 --write-workers 8 --rounds 12'
make selfhost SELFHOST_ARGS='--cpus 16 --jobs 16 --memory 16384 --fork-at 500 --storage sealed --source-write-mib 8192 --write-mib 8192 --write-workers 12 --rounds 12 --ram-readahead --output build/selfhost-sealed.json'
make resume-build RESUME_ARGS='--cache warm evict --rounds 3 --modes lazy private private-all'
python3 bench/large_boot.py --kernels fast ubuntu --modes small --cpus 1 32 --rounds 4
```

The builder targets fetch pinned packages and kernel sources on the host. A GCC guest running as UID 1000 checks input hashes, unpacks its tools in the workspace, starts the repository's kernel build and streams its output over a live pipe. `selfhost` captures the compiler and running subprocesses partway through. The original guest finishes and closes. The restored branch reattaches to the same process, finishes independently and must produce an identical ELF. The harness verifies the transferred bytes and boots the result on Alpine and Ubuntu in a temporary directory. No guest-produced executable runs on the host.

The [sealed run](../bench/results/selfhost-sealed.json) used 16 vCPUs and 16 GiB. At 500 compiler lines, the VMM sealed a checkpoint with 4,788,676 KiB allocated in 792 ms. Preparing the source for writes took another 2.14 s. Both builds returned the same 14,092,960-byte ELF. All 24 boots checked the kernel release, OS identity, user ID, guest writes and rollback. This is one live capture. Compare the entire job with the [file-backed build](../bench/results/selfhost.json) before choosing a storage mode. The runs used different binaries, page policies and host loads.

`resume-build` measures branch startup, optional memory preparation and the next 80 bytes of compiler output using snapshots from five points in one build. The source must complete. Timed branches stop after that output. For each sample the harness warms only that template's allocated ranges or requests their eviction and measures residency. It never flushes the machine's caches. Compare `target_us`, `pss_kib`, `read_kib`, `resident_kib` and `backed_kib` together. Several file templates of a multi-GiB VM can require tens of GiB of temporary storage. Reduce `--points` to a single position for a quick check.

[The completed run](../bench/results/resume-build.json) contains 90 timed restores. `lazy` faults in pages on demand. `private` prepares resident ranges for writing and `private-all` also reads backed ranges from storage. This trades more private memory for earlier progress on some builds. The [initial cold run](../bench/history/development/resume-cold-before.json) and [earlier validation failure](../bench/history/development/resume-live2.json) remain available for diagnosis. Do not mix their timings with the completed run.

`large_boot.py` verifies Linux memory, processor count, UID and the OOM counter at the first response. For paired tests, keep a trusted earlier VMM under `build/` and pass its filename with `--baseline`. Both versions use identical guest files and separate state. The size list covers both sides of the x86 device aperture as well as the largest supported RAM setting.

## Interpret the evidence

Read the raw sample count and configuration with each result. A median of per-round medians and a median of all calls can differ. The harness keeps timing samples in microseconds, memory in KiB and explicit setup metrics where applicable. Relative gains depend on kernel configuration, VM count, host nesting, memory pressure and filesystem behavior.

The [results directory](../bench/results/) contains completed measurements and selected diagnostic evidence. The [development archive](../bench/history/development/) contains earlier builds and controlled experiments. A `.partial` file indicates a run still in progress or one that failed. Check `complete`, artifact hashes and timestamps before using results. Never combine observations from different builds into one ranking.

<!-- nav -->

---

← [Bloodbox engineering report](status.md) &nbsp;·&nbsp; [All pages](README.md)

<!-- /nav -->
