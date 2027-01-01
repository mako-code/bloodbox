# Bloodbox engineering report

<!-- toc -->
- [What runs](#what-runs)
- [Linux measurements](#linux-measurements)
  - [First coding loop](#first-coding-loop)
  - [Durable snapshots](#durable-snapshots)
  - [Earlier development run](#earlier-development-run)
  - [First Node and Python command](#first-node-and-python-command)
  - [Restore a large snapshot](#restore-a-large-snapshot)
  - [Remembered commands](#remembered-commands)
  - [Forks that transfer only changes](#forks-that-transfer-only-changes)
  - [New memory without huge pages](#new-memory-without-huge-pages)
  - [First command in a fork](#first-command-in-a-fork)
  - [Apple silicon](#apple-silicon)
- [Verification](#verification)
  - [Workload results](#workload-results)
- [Limits and next tests](#limits-and-next-tests)
<!-- /toc -->

31 December 2026 · x86-64 Linux on KVM and Apple silicon on Hypervisor.framework

Bloodbox had the lowest median launch time, restore time and idle process memory among the comparable VMs in our Alpine and Ubuntu tests. It also finished the warm five-command repair first, but the lead over Cloud Hypervisor is small: 5% with Alpine and 7% with Ubuntu, where each was ahead in two of the four blocks. The evidence supports a fast experimental runtime for local coding agents. It does not establish a world ranking or production readiness for hostile tenants.

## What runs

- The [Blood controller](../host/main.blood) handles Linux sessions, protocol validation, tool dispatch, edits and the [41-tool MCP catalog](../host/mcp.blood). The [native VMM](../host/native/kvm.c) drives KVM and our virtual devices. The [compact Linux guest](../guest/init.c) runs a static PID 1. Competing runtimes are used for benchmarking.
- [Images](images.md) cover Alpine, Ubuntu and OCI filesystems. There are also [full systems](systems.md) with several drives, [private networks](clusters.md) and [Docker in the guest](docker.md). [Cloud images](cloud.md) include Ubuntu and Debian. The operator can give a full OS guest the command and file service without handing the agent the system console.
- Clients exist for [Python](vms.md), [asyncio](asyncio.md), [Node, Bun and TypeScript](javascript.md) and [MCP](mcp.md). Agents can group edits, test and roll back changes, use persistent interpreters, control jobs and PTYs, exchange binary files and query language servers. Linux can pass a sealed file between VMs without materializing another client-side copy.
- [Snapshots](snapshots.md), [forks](forks.md) and [rollbacks](rollback.md) include memory and devices, disk state, live processes and pending I/O. There are durable snapshots, in-memory marks, 16 nested savepoints, copy-on-write branches, disposable trials and reusable workers. An operator can also clone an isolated group of connected guests.
- The [native Mac implementation](../macos/README.md) has separate arm64 guest kernels, an optional Docker profile, jobs, interpreter cells, terminals, guest TCP, snapshots, templates and savepoints. Rebuild prepared images after upgrading to enable jobs. Native grouped workspace mutations remain outside this version. Some Linux features still lack Mac equivalents.

## Linux measurements

The first public release is v0.1.0. Earlier runs record development build identifiers for each backend. Those identifiers are preserved in the benchmark data.

The [comparison of 31 December 2026](../bench/results/overview.md) ran on a single nested AMD EPYC 7763 host. Its [manifest](../bench/results/matrix.json) covers eight VM runtimes and four other isolation models. For each of two images and 12 runtimes it used 20 fresh starts, 20 five-command coding loops and 200 samples per warm operation across four rotating blocks. It tested v0.1.10 against the newest release of each VM runtime on that day, and the distribution package of QEMU. Other virtual machines were running on the host.

All entries below are medians, with Alpine first and Ubuntu second. Images were already present. Launch and live restore run through the first checked shell output. PSS is the measured process tree's proportional share of resident memory. It excludes some host and kernel costs.

| VM | Launch ms | Idle PSS MiB | Five-call repair ms | Live restore ms |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 24.55 / 25.73 | 16.49 / 19.30 | 4.85 / 7.36 | 30.03 / 30.81 |
| Cloud Hypervisor | 168.56 / 174.30 | 34.43 / 34.44 | 5.10 / 7.87 | 61.31 / 63.29 |
| QEMU | 205.00 / 227.49 | 62.35 / 62.37 | 5.77 / 8.33 | 88.34 / 93.71 |
| Firecracker | 394.14 / 410.63 | 21.90 / 22.12 | 6.70 / 9.09 | 44.79 / 54.30 |
| libkrun | 369.98 / 396.38 | 20.85 / 21.23 | 7.42 / 9.58 | — |
| BoxLite | 1,211.23 / 1,211.34 | 102.72 / 103.88 | 27.36 / 38.08 | — |
| microsandbox | 1,853.07 / 1,887.91 | 70.00 / 70.30 | 41.42 / 102.45 | 433.80 / 454.81 |
| SmolVM | 2,005.41 / 2,082.85 | 108.41 / 108.98 | 11.89 / 19.82 | 518.02 / 826.47 |

**Launch does not compare the same work.** Bloodbox copies a saved boot state, and the others boot a kernel. The first launch of an image makes that state and is not in the table. With `boot="cold"`, Bloodbox took 112 ms with Alpine and 110 ms with Ubuntu, the medians of 10 launches in a separate test on the same day.

Dashes indicate no comparable sample. The [measurement notes](../bench/README.md) explain differences in guest kernels, packaging, networking, SDKs and durability. In particular, microsandbox included NIC initialization and used its own cached images. Cloud Hypervisor acknowledged a snapshot in about 40% of the time, while Bloodbox completed the separately timed sync sooner. Firecracker, QEMU, libkrun and Cloud Hypervisor boot our guest kernel, so they also gain from its [`CPUID` handling](design.md#memory-and-devices) with Ubuntu. Several process isolation tools started faster than a VM. The stock Zeroboot comparison could not load the VM state on this machine. A separate [compatibility experiment](../bench/results/branch.json) used a modified build.

### First coding loop

The comparison above measures a repeated loop. For v0.1.13 we also [timed the first loop](../bench/README.md#first-coding-loop) after `printf ready` in a fresh VM. Each loop creates a script, reads it, checks the wrong answer, edits the script and verifies the fix. Launch and memory measurements are outside the loop timers.

On 31 December 2026 we ran two sets of 40 pairs per image on the nested Linux host. Each VM had 64 MiB, one vCPU and the default page policy. The builds took turns going first and each made a new boot cache every four pairs. These are medians for the two sets separately. PSS is the VMM's proportional memory use immediately after the first loop.

| Image and run | First loop ms, v0.1.12 | First loop ms, v0.1.13 | PSS MiB, v0.1.12 | PSS MiB, v0.1.13 | Second loop ms, v0.1.12 | Second loop ms, v0.1.13 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Alpine 1 | 11.9 | 11.1 | 21.1 | 16.9 | 6.7 | 6.7 |
| Alpine 2 | 12.5 | 10.8 | 21.0 | 16.9 | 7.2 | 6.6 |
| Ubuntu 1 | 21.7 | 18.8 | 24.4 | 19.7 | 9.3 | 9.3 |
| Ubuntu 2 | 19.8 | 19.1 | 27.6 | 27.6 | 9.4 | 9.4 |

The [smaller initial allocation and page fault check](design.md#memory-and-devices) helped most when short commands would otherwise fill several MiB of guest RAM. The first loop was faster in 49 of 80 pairs on each image. Host load matters. In the second Ubuntu run most VMs had already reached 27 MiB by the time they printed `ready`, so the change saved little. The two builds still use the same timer for that first command.

On 1 January 2027 we repeated the [first-loop benchmark](../bench/README.md#first-coding-loop) with Cloud Hypervisor v55.0 in each round. These are medians over two runs of 40 rounds per image on the same host. Each runtime had one vCPU, 64 MiB and the same filesystem and shell commands. Bloodbox copied a cached boot and used the Python SDK. Cloud Hypervisor booted the PCI kernel and used a vsock agent. Launch ends at `printf ready`. PSS covers just the VMM process.

| Guest and runtime | Launch ms | First loop ms | Second loop ms | Idle PSS MiB | PSS after first loop MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Alpine v0.1.13 | 24.94 | 8.46 | 5.42 | 16.56 | 16.89 |
| Alpine v0.1.14 | 25.37 | 7.76 | 5.26 | 17.01 | 17.16 |
| Alpine Cloud Hypervisor | 165.95 | 6.52 | 5.39 | 34.05 | 34.05 |
| Ubuntu v0.1.13 | 26.20 | 14.55 | 7.85 | 19.39 | 19.75 |
| Ubuntu v0.1.14 | 27.03 | 13.43 | 7.77 | 19.69 | 19.89 |
| Ubuntu Cloud Hypervisor | 177.39 | 15.45 | 7.85 | 34.06 | 34.06 |

With [up to 512 KiB of extra pages prepared around saved ranges](design.md#memory-and-devices), v0.1.14 finished the first loop sooner than v0.1.13 in 64 of 80 Alpine rounds and 60 of 80 Ubuntu rounds. Cloud Hypervisor was faster on Alpine and Bloodbox was faster on Ubuntu. The extra preparation added 0.43 ms and 0.83 ms to median launch and under 0.5 MiB to idle PSS. We also added launch and first-loop time for each VM. The median fell from 33.94 to 33.14 ms on Alpine and from 41.11 to 40.83 ms on Ubuntu.

### Durable snapshots

Starting with v0.1.11, Bloodbox [reuses unchanged pages from the saved boot state](design.md#copy-on-write-checkpoints). We measured the development build before the compiler update, so both versions used Blood 0.0.28. These are median milliseconds on the same nested Linux host on 31 December 2026. Every save waited for the file and directory to reach disk. The two builds used the same boot file and alternated which ran first in 32 pairs of new 64 MiB VMs per image. Each VM changed a one-line file before each save. Restore includes opening the first snapshot and checking the file.

| Operation | Alpine v0.1.10 | Alpine v0.1.11 dev | Ubuntu v0.1.10 | Ubuntu v0.1.11 dev |
| --- | ---: | ---: | ---: | ---: |
| First save | 34.0 | 34.9 | 50.0 | 32.6 |
| Second save | 40.8 | 27.2 | 47.0 | 30.4 |
| Third save | 114.5 | 30.7 | 139.5 | 31.2 |
| Restore and read | 29.1 | 28.0 | 34.1 | 32.4 |

The third save was faster in all 32 pairs on both images. In v0.1.10 it could read most of the second snapshot from disk just to compare pages. Using the cached boot file can write more data but avoid those reads. The first Alpine save varied with disk load. The development build was faster in 21 of 32 pairs, with a slightly higher median. In two separate runs of 12 and 16 VMs per build, the medians went from 40 to 32 ms and from 39 to 48 ms respectively.

For a larger change, each of 12 new 128 MiB VMs per build and image wrote 40,000,000 random bytes to a file, verified the length and saved three times without further edits. The builds alternated in groups of three.

| Save after the 40 MB write | Alpine v0.1.10 | Alpine v0.1.11 dev | Ubuntu v0.1.10 | Ubuntu v0.1.11 dev |
| --- | ---: | ---: | ---: | ---: |
| First | 56.3 | 60.1 | 65.2 | 68.1 |
| Second | 35.1 | 24.8 | 33.5 | 27.9 |
| Third | 58.9 | 60.9 | 62.5 | 63.7 |

The second save could reuse the previous file while it was still in memory. The first and third saves had to write most of the new data and were slightly slower. These development runs are separate from the published comparison above.

For v0.1.12, we tested [filling gaps in copied memory](design.md#memory-and-devices) during the first command after a restore. In two runs of 48 pairs per image, we repeated the three small edits and saves above and timed opening the first snapshot through reading the file with `cat`. On Ubuntu the median went from 64.1 to 38.4 ms and from 63.5 to 40.6 ms. On Alpine it went from 33.1 to 32.7 ms and from 31.2 to 30.6 ms. The two builds alternated on the same nested host. Load affects how often a short command runs long enough to trigger memory preparation.

In a separate test of 28 pairs per workload, the first Python command after a restore took 140 ms instead of 149 ms. Writing 6 MB in Ubuntu took 96 ms instead of 92 ms. These measurements include opening the VM.

### Earlier development run

The [comparison of 29 December](https://github.com/mako-code/bloodbox/blob/v0.1.9/bench/results/overview.md) predates [cached startup](performance.md#cached-startup). A run on 30 December 2026 compared a development build of v0.1.4 with v0.1.3 and the two closest VM runtimes on the same host. It used four interleaved blocks with 20 launches and 200 calls each. Other virtual machines were running on the host. Values are Alpine / Ubuntu medians in milliseconds and MiB. The raw files stay in a local directory, so treat this as a development measurement.

| Runtime | Launch | Shell | Coding loop | File read | Live restore | Synced save | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 25.38 / 24.88 | 0.61 / 0.83 | 5.26 / 7.64 | 0.07 / 0.06 | 28.35 / 30.57 | 41.62 / 45.62 | 16.23 / 17.47 |
| Bloodbox v0.1.3 | 25.14 / 25.76 | 0.57 / 1.28 | 5.22 / 13.05 | 0.07 / 0.05 | 26.40 / 28.62 | 43.12 / 44.45 | 16.38 / 17.44 |
| Cloud Hypervisor | 163.64 / 177.01 | 0.67 / 1.38 | 5.68 / 13.62 | 0.20 / 0.22 | 61.92 / 65.17 | 79.57 / 80.33 | 34.12 / 34.12 |
| Firecracker | 398.34 / 410.83 | 0.82 / 1.54 | 6.04 / 13.50 | 0.27 / 0.29 | 45.11 / 55.26 | 80.22 / 80.94 | 21.90 / 22.12 |

The Ubuntu gain comes from [answering `CPUID` in the guest](design.md#memory-and-devices). The other two runtimes booted the guest kernel of v0.1.3 without this change. In Alpine the lead over Cloud Hypervisor is small and v0.1.3 was as fast. The table shows saves that wait for the disk, which is the default in Bloodbox. In a separate run without this wait, a Bloodbox save took 7.7 / 9.6 ms with `durable=False` (30 VMs per image) and a Cloud Hypervisor save about 16 / 17 ms. A host crash can lose such a save. Idle memory is measured after one command. A Bloodbox VM grows to about 27 MiB with Alpine and 29 MiB with Ubuntu during a coding loop. Bloodbox launches from saved boot state, and the others boot a kernel. A cold Bloodbox boot takes about 80 ms and starts with about 16 MiB. Starting with v0.1.10, the VMM [prepares less memory](design.md) for short commands: after four loops a VM takes about 17 MiB with Alpine and 24 MiB with Ubuntu, and the first loop, which the table leaves out, takes about 9 ms and 19 ms instead of 13 and 42 in v0.1.9. Closing a VM takes about 16 ms, nearly all of it in the host kernel's KVM teardown.

### First Node and Python command

Starting with v0.1.5, the saved boot state contains the image's [loaded interpreter](performance.md#cached-startup) and the Python image has a [compiled standard library](testing.md#python-startup). These are medians in milliseconds from 30 December 2026 on the same nested host. The Node rows compare v0.1.4 with a development build of v0.1.5 in alternating processes, with 12 VMs each. The Python rows compare the official image with the new one on that build, with 10 VMs each. Treat them as development measurements.

| Command | Before | v0.1.5 development build |
| --- | ---: | ---: |
| First `node -e` in a new VM | 498 | 167 |
| First `node -e` in a fork | 806 | 201 |
| `import json, re, subprocess`, first / later | 548 / 387 | 171 / 76 |
| `import asyncio, http.client, unittest, argparse, dataclasses`, first / later | 1,725 / 1,415 | 519 / 233 |

An idle Node VM uses 80 MiB instead of 18, and 82 instead of 108 after its first Node command.

### Restore a large snapshot

Starting with v0.1.6, Bloodbox also copies checkpoints with 256 MiB to 1 GiB of data while a command runs, if the host has plenty of free huge pages. The test restores a Node project after `npm install` with 370 MiB of saved data, 4 vCPUs and a network. These are medians in milliseconds from 30 December 2026 on the same nested host, with 4 alternating restores per build. Both builds had the smaller read-ahead of images. Treat them as development measurements.

| Step | Before | Development build |
| --- | ---: | ---: |
| First `npm test` after the restore | 3,903 | 1,131 |
| Second `npm test` | 1,555 | 828 |
| Rewind | 26 | 22 |

The VM then holds 375 MiB of private memory instead of 91.

### Remembered commands

A development build [kept the result](remember.md) of two commands in a Node VM with 1 GiB: `npm install` of Vitest and TypeScript, then `npm test`. This is the first run and the median of three later VMs, in milliseconds, from 30 December 2026 on the same nested host.

| Step | First VM | Later VMs |
| --- | ---: | ---: |
| `npm install` | 11,646 | 37 |
| `npm test` | 4,730 | 32 |
| Another `npm test`, not remembered | 1,430 | 2,161 |

The first VM's times include saving 377 and 322 MiB. The next real command is slower in the later VMs. In a second test with 4 vCPUs it took about 0.6 s longer, once per VM. Copying all memory before the command (`restore="copy"`) did not help, and KVM handled fewer than 20 page faults during it. The rest of the delay is outside the VMM, probably in the outer hypervisor of this nested host. It has not been measured on bare metal.

### Forks that transfer only changes

Starting with v0.1.8, `vm.fork()` on Linux [transfers only the pages that differ](design.md) from the saved boot state. These are medians in milliseconds from 31 December 2026 on the same nested host, with v0.1.7 and a development build alternating. Each has 40 forks per build, 10 for the last column, of a new VM that has run `true`. Other virtual machines were running on the host. Treat them as development measurements.

| Image | Fork | Fork and `true` | Eight forks at once |
| --- | ---: | ---: | ---: |
| Alpine, v0.1.7 | 27.2 | 40.8 | 118 |
| Alpine | 12.6 | 26.1 | 49 |
| Ubuntu, v0.1.7 | 31.9 | 46.3 | 150 |
| Ubuntu | 13.7 | 28.0 | 48 |
| Python, v0.1.7 | 36.7 | 50.9 | 184 |
| Python | 13.5 | 28.0 | 63 |
| Node, v0.1.7 | 73.7 | 90.0 | 428 |
| Node | 18.0 | 33.7 | 97 |

The template that every live fork keeps for its rewinds holds 0.4 to 0.7 MiB instead of 14 to 56. The gain shrinks as the source changes more memory: after a Node program had changed 41 MiB, fork and `true` took 94 ms instead of 109. Launches did not change. With small pages forced, a Node fork is copied at the start instead of shared. Fork and `true` then took 52 ms instead of 125, and a rewind 5.1 instead of 1.4.

These runs were made before the last fixes of this change. Single Alpine and Node forks took as long afterwards. On a host whose KVM cannot prefault memory, a Python fork took 13 ms instead of 45 and an Alpine fork 13 instead of 53. That was measured with a build that ignored the feature.

### New memory without huge pages

A busy host can run out of free 2 MiB pages. Each new 4 KiB page of a guest then costs a fault, up to 0.1 ms on a nested host. Starting with v0.1.9, the VMM [prepares new memory in bulk](design.md) while a command fills it. These are milliseconds from 31 December 2026 on the same nested host, with v0.1.8 and a development build alternating, small pages forced and 512 MiB of guest RAM. Each value is the mean of the medians of two series with 3 VMs per build. Other work was running on the host. Treat them as development measurements.

| Second command in a new VM | v0.1.8 | v0.1.9 development build |
| --- | ---: | ---: |
| `apk --version` | 148 | 74 |
| `npm --version` | 1,237 | 626 |
| Node, 500,000 objects | 1,937 | 882 |
| Write a 64 MB file | 2,235 | 1,067 |
| Fill 256 MiB from 4 processes, 4 vCPUs | 5,169 | 942 |
| `node -e 1` | 283 | 275 |

Resident memory after the command was between 11 MiB less and 23 MiB more. Commands that finish within about 5 ms take as long as before. The option `ram_readahead` was meant for this case, but it had no effect from v0.1.6 to v0.1.8 because of a missing header. It now controls the new code, which is on by default.

### First command in a fork

A fork starts without the page mappings of its parent, and each missing page costs a fault. That is expensive on a nested host. Starting with v0.1.2, forks leave out memory that the guest has freed and map the rest in bulk when a command runs longer than 15 ms. The disk driver also requests its ranges again after a savepoint, rollback or fork. These are medians in milliseconds from 30 December 2026 on the same nested host, with v0.1.1 and a development build of v0.1.2 alternating. Each had 4 to 16 forks. Treat them as development measurements.

| First command in a fork | v0.1.1 | v0.1.2 development build | Warm parent |
| --- | ---: | ---: | ---: |
| `echo` | 10.8 | 11.9 | 1.2 |
| Python loop | 114 | 124 | 92 |
| GCC, one small file | 560 | 258 | 62 |
| Node, one short script | 994 | 344 | 54 |
| `go build`, small program | 1,595 | 1,155 | 121 |
| Read 32 MiB from the data disk | 685 | 172 | 7 |
| Write 32 MiB to the data disk | 1,463 | 330 | 11 |

After a savepoint, the same 32 MiB write to a file-backed disk took 252 ms instead of 1,025 ms. Anonymous memory per fork rose from 8.5 to 19 MiB for GCC, from 20 to 29 MiB for Node and from 19 to 42 MiB for Go. Commands that finish within 15 ms do not pay for the bulk step. A bare-metal host has cheaper faults and should gain less.

v0.1.2 also copies a fork with 96 to 256 MiB of saved data into huge pages when a command runs long. This came after the table above. In a separate run of 8 forks per build, the first `go build` took 544 ms instead of 959 ms and the second 115 ms instead of 146 ms. The cost is memory and slower rewinds: such a fork held 221 MiB of anonymous memory instead of 42 MiB, and a rewind took 59 ms instead of 20 ms. The GCC and Node checkpoints are smaller and did not change. In a third run of 4 to 8 forks per build, the first build took 561 ms instead of 1,132 ms with two vCPUs, 593 ms instead of 1,110 ms with four, and 540 ms instead of 1,009 ms with a network. Guests with an extra disk do not use this path.

Up to four threads then share these copies. In a run of 8 forks per build, a rewind of such a Go fork took 18 ms instead of 52 ms. The first build was between 1% and 15% faster in two runs. A second change matters on a host without free 2 MiB pages, where a launch from saved boot state used to fault in each small page. It now prepares these mappings in bulk. With small pages forced, an Alpine launch including one command took 26 to 28 ms instead of 59 to 73 ms. With free huge pages it took about 22 to 28 ms in both builds. v0.1.1 rewound the same Go fork in 9 ms, because it never copied the memory.

Starting with v0.1.3, small forks also rewind in place. The first rewind used to replace the copy by a mapping of the checkpoint, and the next command had to fault it in again. These are medians in milliseconds from 9 forks per build, with v0.1.2 and a development build of v0.1.3 alternating on the same host.

| Fork | v0.1.2 | v0.1.3 development build |
| --- | ---: | ---: |
| `echo` after the first rewind | 35.1 | 1.0 |
| Sort 60,000 lines after the first rewind | 77 | 9.3 |
| Python script after the first rewind | 549 | 182 |
| Python script with a 32 MiB heap after the first rewind | 1,175 | 69 |
| The first rewind itself, Alpine / Python | 5.9 / 6.2 | 2.2 / 3.7 |
| Later rewinds, Alpine / Python | 0.6 / 3.8 | 1.8 / 3.5 |
| Fork and first `echo`, small pages forced | 68 | 41 |
| Fork and first `ls` in Ubuntu, small pages forced | 94 | 64 |

Later rounds take about as long as before. A rewound Alpine fork now keeps 18 MiB of private memory instead of 1 MiB, and `restore="shared"` avoids that. Without huge pages, only checkpoints of up to 20 MiB are copied at the start. Python and larger guests did not gain from it.

[Developer tasks](../bench/results/developer.md) matched the executable digest across runtimes and verified actual output. The direct-access Bloodbox profile delivered the first Python, Node and GCC results in 143, 311 and 314 ms respectively. The ordinary profile often ran faster after startup. Cloud Hypervisor led the warm Node task, and Firecracker led warm GCC and used less memory for that workload. The GCC direct-access first-task p95 was 1,191 ms, so the median understates slow launches.

[Node](../bench/history/development/js-channel-node.json) and [Bun](../bench/history/development/js-channel-bun.json) also ran a separate four-round transport experiment. In Node, opt-in shared memory with 128 µs of client polling and 64 µs of guest polling gave a 6 µs median ping and 15 µs median read. A ping checks the channel, whereas a fresh shell has to run another process. Ping p95 rose from 260 to 299 µs versus pipes. The default uses pipes. See the [reproduction commands](testing.md).

### Apple silicon

Version 0.1.6 was built and tested on an M5 Max with macOS 27.3, on mains power. All macOS tests pass, and so do the shared Python and Node tests that do not need Linux. One test of background jobs failed now and then because of a race in the test itself, which has since been fixed. Bun was not installed.

These are medians in milliseconds from 31 December 2026, through the Python SDK, with 50 samples (500 for the call in a running VM). The whole run was repeated once. This is hardware without an outer hypervisor, so do not compare the values with the Linux tables on this page.

| Step | Run 1 | Run 2 |
| --- | ---: | ---: |
| New Alpine VM and `true` | 10.7 | 11.6 |
| `true` in a running VM | 0.124 | 0.126 |
| Fork and `true` | 14.9 | 15.5 |
| Restore in place and `true` | 2.8 | 2.9 |
| New VM from a snapshot and `true` | 8.9 | 9.7 |
| New Python VM and first `python3 -c` | 19.7 | 20.9 |
| New Node VM and first `node -e` | 33.2 | 34.3 |

Starting with v0.1.7, `bloodbox snapshot` on macOS also starts the image's `node` and `python3` once, so that their files are already in memory. These are medians in milliseconds of 30 runs per build, in random order on the same Mac. Snapshots have to be created again to benefit, and cold starts do not change.

| Prepared snapshot | v0.1.6 | v0.1.7 development build |
| --- | ---: | ---: |
| First `node -e` | 23.7 | 14.6 |
| First `python3 -c` | 9.5 | 8.1 |
| Fork of an unused Node VM and `true` | 15.6 | 20.1 |
| First `node -e` in that fork | 29.2 | 21.8 |
| Fork of an unused Python VM and `true` | 15.4 | 16.5 |

An idle Node VM uses 10.0 MiB instead of 7.9, and 21.9 instead of 107.8 after three Node commands. The Node snapshot takes 57 MiB more on disk.

Forks are also faster in v0.1.7: the new process starts while the state of its parent is still being written, and the compiled sandbox rules and a smaller interrupt state are reused. These are medians in milliseconds of 40 runs per build, in random order on the same Mac. "Before" already contains the change above.

| Step | Before | v0.1.7 development build |
| --- | ---: | ---: |
| Fork of an Alpine VM that has run a command, and `true` | 16.2 | 6.5 |
| Fork of an Alpine VM that never ran one, and `true` | 18.6 | 12.1 |
| Fork of a Node VM and `true` | 19.2 | 9.4 |
| Fork of a Node VM and first `node -e` | 40.8 | 23.0 |
| Ten forks in a row | 152 | 63 |
| Eight forks at once | 117 | 47 |
| Launch from a prepared snapshot and `true` | 9.5 | 6.6 |

The two Alpine rows have 120 runs with a pause of 10 ms before each. The other rows have no pause, and their VMs had run a command before. Without that, each fork loads the shell from the disk itself. After a second without work a fork takes longer: 17.6 ms instead of 30.9 in 11 runs. Some forks still stall for 25 ms or more: 76 of 1,200 with the new build and 64 of 1,200 before.

Most of the time after a pause goes into starting the VMM process, before its own code runs. Hypervisor.framework loads about 650 system libraries, and macOS starts a process on slower cores when the Mac was idle. Starting with v0.1.8, the SDKs therefore start the process for the next fork in advance. These are medians in milliseconds of a fork and `true` from a VM that had run a command, 60 per build in random order:

| Pause before the fork | v0.1.7 | v0.1.8 development build |
|---|---:|---:|
| 10 ms | 11.7 | 8.0 |
| 100 ms | 17.6 | 11.7 |
| 1 s | 17.8 | 12.1 |

The first fork of a VM, and one after more than 30 s without a fork, take as long as before. In 8,280 later forks with timestamps, the 7 stalls of 25 ms or more were in the creation or removal of a file by macOS. Why they were more frequent before is not known.

## Verification

The [Linux checks](testing.md#start-with-the-small-suite) covered a fresh checkout and a build with the optional guest profiles installed. The suites overlap. The base build booted Alpine and Ubuntu without any prebuilt local assets.

| Linux build | Python | Node | Bun |
| --- | --- | --- | --- |
| Default | 256 passed, 174 skipped | 64 passed, 14 skipped | 64 passed, 14 skipped |
| Extended | 428 passed, 2 skipped | 79 passed | 79 passed |

Both builds passed the Blood tests, lint, C syntax checks and TypeScript checks. The two remaining Python tests require native macOS. The [Linux quick start](quickstart.md), Python fork and MCP examples ran against real guests. Both Linux comparison reports matched their saved samples.

### Workload results

- [Compact Linux](../bench/results/os-compact.json) and [Ubuntu kernel](../bench/results/os-ubuntu.json) completed 97 stages each across 1 to 32 vCPUs. Each included 128 concurrent branches and a 100,000-call soak. [Test details](testing.md) cover stress-ng, sysbench, SQLite, fio, interprocess communication and the historical timeout and stack issues.
- [Docker](../bench/results/docker.json) ran 512 containers in 64 waves, with builds, limits, persistent guest data, 16 live rewinds and 16 branches. It runs offline inside the guest. Access to the Docker socket confers guest-root authority.
- [Randomized savepoints](../bench/results/savepoint-stress.json) passed 42,000 actions across 42 configurations. [Memory testing](../bench/results/savepoints.json) checked 2,448 complete heaps. The [ext4 test](../bench/results/volume-levels.json) checked 1,728 whole-file digests. With 16 levels and one changed field per 4 KiB page of a 32 MiB heap, median additional PSS fell from 523.9 to 42.5 MiB. Fully unrelated replacement pages still took 526.7 MiB.
- A [live Linux build](../bench/results/selfhost-sealed.json) used a 16-vCPU, 16 GiB guest. Sealing the running VM took 792 ms in this run. The original and resumed builds produced byte-identical 14,092,960-byte kernels. The harness verified 24 boots. This single capture time excludes preparation and branch startup.
- The [M5 Max jobs run](../macos/bench/results/jobs-stress-0.15.0.json) covered 1,960 VMs, 5,090 jobs, 1,644 branches and 913 rollbacks with zero reported output differences or leftover files. The [native test notes](../macos/bench/results/README.md#version-0150) describe a multi-vCPU interrupt ordering fix and the prior failures. Mac tests covered Python and Node. Bun and the TypeScript compiler were unavailable there. The last SDK adjustments to job status and `keep_running` were rerun on Linux only.

## Limits and next tests

Use vetted images with a trusted operator. The VMM has no independent security audit. Keep tenants separated at host level and read the [trust boundaries](design.md#trust-boundaries). RAM, disk and live connections in a checkpoint may contain secrets. Guest rollback cannot undo an effect on an external system.

Before publishing performance claims, rerun the [matrix](../bench/README.md) on the final binaries, add independent bare-metal hosts and rerun the [developer workloads](../bench/results/developer.md). Prioritize warm process creation and GCC tail latency. The [mount experiment](../bench/history/development/exec-mounts.json) showed mixed results. The [bulk upload prototype](../bench/history/development/bulk-focused.json) remains separate from the integrated runtime. The [disk hint experiment](../bench/history/development/volume-hints.json) was replaced by the version described above.

<!-- nav -->

---

← [How Bloodbox executes a tool](design.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Verification on real machines](testing.md) →

<!-- /nav -->
