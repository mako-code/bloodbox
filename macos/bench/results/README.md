# Apple silicon benchmark history

These measurements come from real Linux guests on an Apple M5 Max. The numbers are specific to the workload, guest image and host load. Each section records the development build tested. These numbers predate the public release series that begins with v0.1.0. Run commands below from `macos/` and see the [native guide](../../README.md) for setup.

[Background jobs](jobs-0.15.0.json) · [Job stress](jobs-stress-0.15.0.json) · [Docker stress](docker-stress-0.14.0.json) · [Savepoints](savepoints-stress-0.13.0.json) · [microsandbox](microsandbox-0.8.7.json)

<details>
<summary>Browse raw measurements by version</summary>

The version links jump to the test notes. The other links open the original JSON. Paired runs appear under the newer of the two versions.

| Version | Workload | Comparison |
| --- | --- | --- |
| [0.15.0](#version-0150) | [Jobs](jobs-0.15.0.json) · [Stress](jobs-stress-0.15.0.json) | [0.14.0](compare-0.14.0-0.15.0.json) |
| [0.14.0](#version-0140) | [Docker](docker-0.14.0.json) · [Stress](docker-stress-0.14.0.json) | [0.13.0](compare-0.13.0-0.14.0.json) |
| [0.13.0](#version-0130) | [Savepoint stress](savepoints-stress-0.13.0.json) · [Depth](levels-0.12.0-0.13.0.json) · [Exports](exports-0.12.0-0.13.0.json) | [0.12.0](compare-0.12.0-0.13.0.json) |
| [0.12.0](#version-0120) | [Savepoints](savepoints-0.12.0.json) · [Stress](savepoints-stress-0.12.0.json) · [Marks](marks-0.11.0-0.12.0.json) | [0.11.0](compare-0.11.0-0.12.0.json) |
| [0.11.0](#version-0110) | [Loopback](loopback-0.11.0.json) · [Stress](loopback-stress-0.11.0.json) | [0.10.0](compare-0.10.0-0.11.0.json) |
| [0.10.0](#version-0100) | [Terminal](terminal-0.10.0.json) · [Stress](terminal-stress-0.10.0.json) · [Cells](cells-stress-0.10.0.json) | [0.9.0](compare-0.9.0-0.10.0.json) |
| [0.9.0](#version-090) | [Cells](cells-0.9.0.json) · [Stress](cells-stress-0.9.0.json) | [0.8.0](compare-0.8.0-0.9.0.json) |
| [0.8.0](#version-080) | [Mixed steps](steps-0.8.0.json) · [Stress](steps-stress-0.8.0.json) | [0.7.0](compare-0.7.0-0.8.0.json) |
| [0.7.0](#version-070) | [Templates](templates-0.7.0.json) · [Stress](template-stress-0.7.0.json) | |
| [0.6.0](#version-060) | [Processes](processes-0.6.0.json) · [Stress](process-stress-0.6.0.json) | [First use](first-use-0.5.2-0.6.0.json) |
| [0.5.2](#version-052) | [Developer tools](developer-0.5.2.json) | [First use](first-use-0.5.1-0.5.2.json) |
| [0.5.1](#version-051) | [Soak](soak-0.5.1.json) | [Output capture](exec-capture-0.5.0-0.5.1.json) |
| [0.5.0](#version-050) | [Grouped execution](exec-many-0.5.0.json) · [SDK stress](sdk-stress-0.5.0.json) · [Soak](soak-0.5.0.json) · [Marks](marks-0.4.0-0.5.0.json) · [Stalls](stalls-0.4.0-0.5.0.json) · [Endurance](endurance-0.4.0-0.5.0.json) | [0.4.0](compare-0.4.0-0.5.0.json) · [microsandbox](microsandbox-0.8.7.json) |
| [0.4.0](#version-040) | [SDK stress](sdk-stress-0.4.0.json) · [Soak](soak-0.4.0.json) · [Marks](marks-0.3.1-0.4.0.json) · [Stalls](stalls-0.3.1-0.4.0.json) · [Endurance](endurance-0.3.1-0.4.0.json) | [0.3.1](compare-0.3.1-0.4.0.json) |
| [0.3.1](#version-031) | [SDK stress](sdk-stress-0.3.1.json) · [Soak](soak-0.3.1.json) · [Marks](marks-0.3.0-0.3.1.json) · [Stalls](stalls-0.3.0-0.3.1.json) | [0.3.0](compare-0.3.0-0.3.1.json) |
| [0.3.0](#version-030) | [Checkpoints](checkpoints-0.3.0.json) · [Soak](soak-0.3.0.json) | [0.2.0](compare-0.2.0-0.3.0.json) · [microsandbox](microsandbox-0.7.11.json) |
| [0.2.0](#version-020) | [Default](results-m5max.json) · [Under load](results-m5max-loaded.json) | [0.1.0](compare-0.1.0-0.2.0.json) |
| 0.1.0 | [Initial run](results-m5max-0.1.0.json) | |

</details>

## Version 0.15.0

New: background jobs and `background_jobs` in `info`. Kernels are unchanged. The agent has grown by 4.1 KiB. Snapshots and checkpoints of 0.14.0 work in 0.15.0, without jobs, and the other way round. To update: `make`, then `bloodbox snapshot` for each image whose prepared snapshot should have jobs (`make setup` does it for alpine and ubuntu, `make docker` for docker).

**Fixed: a vCPU that never woke up again.** In a VM with several vCPUs that came from a template or went back to a mark or savepoint, or after a trial or an undone group, one vCPU could stay asleep for ever. What the guest gave it to do then never ran, up to a VM that stopped answering. It took an interrupt from one vCPU to another within the
few microseconds between the halts of the two: each vCPU saved its state as soon as it had halted itself, so the copy lacked an interrupt that was sent later. Now nothing is saved before all have halted. Versions up to 0.14.0 have this in all of these operations; named and prepared snapshots store the interrupt controller as a whole and were not affected.
The stress test below found it. In 1700 branches of VMs with 2 to 8 busy vCPUs it happened twice, and not once in 11000 since. With the gap widened to 1 ms in an altered build, 8 of 116 VMs were hit with the old order and none of 300 with the new one. A savepoint with 4 vCPUs takes about 0.02 ms longer.

**What jobs cost** (`python3 -I bench/jobs.py OUT.json`), p50 / p95 in ms as seen by the client:

| | alpine, 1 vCPU | ubuntu, 4 vCPUs, 1 GiB |
|---|---|---|
| exec of true, no job | 0.119 / 0.18 | 0.156 / 0.205 |
| start, wait for, stop: job of true | 0.172 / 0.26 | 0.194 / 0.35 |
| the same as a live process | 0.166 / 0.262 | 0.182 / 0.237 |
| exec of true after that, no job | 0.134 / 0.256 | 0.153 / 0.19 |
| exec of true next to an idle job | 0.112 / 0.166 | 0.147 / 0.198 |
| start of a job next to it | 0.086 / 0.198 | 0.139 / 0.184 |
| `job_poll` of an idle job | 0.027 / 0.033 | 0.034 / 0.042 |
| jobs | 0.024 / 0.03 | 0.029 / 0.043 |
| `job_pause` and `job_resume` | 0.056 / 0.16 | 0.169 / 0.198 |
| `job_poll` of 64 KiB from one that floods | 0.41 / 0.551 | 0.444 / 0.583 |
| `job_poll` of 16 KiB from it | 0.12 / 0.151 | 0.183 / 0.296 |
| exec of true next to it | 0.105 / 0.234 | 0.173 / 0.21 |
| MiB/s that it writes, with nobody reading | 284 | 3591 |
| 8 jobs of 20 ms together | 22.1 / 23.2 | 22.9 / 23.8 |
| the same 8 one after another with exec | 170 / 171 | 175 / 178 |
| savepoint, poll, rollback with a running job | 0.889 / 1.22 | 1.51 / 2.01 |
| branch with a running job, up to its first poll, and end | 10.1 / 10.7 | 10.4 / 10.9 |

| idle VM of alpine, 1 vCPU | CPU, ms per s | MiB charged |
|---|---|---|
| no job | 0.081 | 8.27 |
| one job that sleeps | 0.067 | 8.94 |
| eight | 0.068 | 10.79 |
| eight whose 128 KiB of output are full | 0.071 | 13.4 |

In the Docker profile, `docker run --rm` of true takes 40.3 / 45.9 ms with `exec`, and eight of them as jobs together 109 / 111.

* Ordinary VMs are as fast as with 0.14.0 and take no more memory (`bench/compare.py`): the differences are at most 3%, in both directions, with other programs loading the Mac, and were at most 1% in a quieter run just before the last change to `src/vm.c`.
* **Stress** (`python3 -I bench/jobs_stress.py 45 8 OUT.json`): 1960 VMs, 5090 jobs, 2124 pauses, 1644 branches, 913 rollbacks, 949 VMs killed in the middle of a wait. 9062 comparisons with a model and 25 million lines of output, no difference, and no process, thread or file left. Every line of every tail was compared with what must be at that place.
* `tests/test_jobs.py`: 69 runs of 17 tests on Alpine and Ubuntu with 1 and 4 vCPUs, and in the Docker profile. They also pass with a build of the VMM with address and undefined behaviour sanitizers.

## Version 0.14.0

New: the Docker profile, and `docker` in `info`. The ordinary kernel is byte for byte that of 0.6.0 to 0.13.0. The agent has grown by 2.1 KiB, and snapshots and checkpoints of 0.13.0 work in 0.14.0 and the other way round. `make` is enough to update; `make docker` adds the profile, in about 45 s after its downloads. Because `kernel/build.sh` and `scripts/oci.py` have changed, the next `make setup` builds the ordinary kernel again, with the same bytes, and `make dev-images` those images from the cache.

**What Docker costs** (`python3 -I bench/docker.py OUT.json`), p50 / p95 in ms as seen by the client:

| | prepared snapshot, 1 vCPU, 1 GiB | cold boot, 4 vCPUs, 2 GiB |
|---|---|---|
| start of the process to the end of `docker version` | 21.3 / 22.2 | 185 / 220 |
| first `docker run --rm alpine true` (once) | 70 | 248 |
| `docker run --rm alpine true` | 41.9 / 50.0 | 59.2 / 77.7 |
| the same with `--network none` | 34.2 / 40.1 | 35.8 / 38.0 |
| eight at once | 283 / 302 | 264 / 283 |
| `docker exec` of true in a running container | 13.6 / 17.1 | 14.6 / 15.6 |
| `exec` of true without a container | 0.12 / 0.16 | 0.16 / 0.19 |
| `docker build` of two steps, nothing cached | 85 / 98 | 97 / 135 |
| the same, all cached | 49 / 55 | 53 / 56 |
| savepoint, `docker exec`, rollback | 59 / 83 | 89 / 96 |
| savepoint, `docker run`, rollback | 131 / 138 | 166 / 171 |
| savepoint and release alone | 0.30 / 0.31 | 0.52 / 0.58 |
| template of the VM with a running container | 38.5 / 38.8 | 39.9 / 47.4 |
| branch of it, up to a `docker exec` in that container | 60 / 77 | 55 / 79 |
| CPU of the VMM per `docker run` | 35 | 56 |
| CPU when idle, percent of a core | 0.5 | 1.4 |

| the same work, 4 vCPUs, 2 GiB, median ms | directly in an ordinary VM of the image | in a container |
|---|---|---|
| C project of 33 files, `make -j4` | 3236 | 3216 |
| Python: JSON, sort and hash | 130 | 150 |
| Python: 6000 small files, in `/workspace` as a volume | 260 | 282 |
| Python: 6000 small files, in the layer of the container | 259 | 299 |
| Python: 256 MiB written and synced, in the layer | 79 | 89 |
| `true` | 0.3 | 16.5 |

`docker build` of that C project in two stages takes 3389 ms.

| MiB that macOS charges per VM | after its command | idle for 6 s |
|---|---|---|
| alpine from its snapshot, for comparison | 7.7 | 9.3 |
| engine from the snapshot | 28.9 | 40.0 |
| engine from the snapshot, 5 containers | 138 | 140 |
| branch of a VM with 5 containers | 39.8 | 51.4 |
| engine, cold boot | 268 | 268 |

* Starting a program in a container costs about 14 ms (`docker exec`), and the start of Python in one is part of the difference in the short Python jobs. Work that runs for longer is as fast as without Docker. For many short commands use `exec` of the VM, a live process or a cell inside of `docker exec -i`.
* A `docker exec` after a savepoint takes about 20 ms longer, for some 2200 pages that are written for the first time. With a mark instead it is about 13 ms.
* Without the larger cache for this profile an idle engine from the snapshot grew from 29 to 104 MiB: dropping the engine's programs from the page cache turned pages shared between VMs into own ones.
* Ordinary VMs differ from 0.13.0 by 1% or less in starts and commands, and take no more memory (`bench/compare.py`).
* **Stress** (`python3 -I bench/docker_stress.py 45 6 OUT.json`): 411 VMs with containers, 326 live branches, 270 savepoints, 162 rollbacks, 190 trials, 208 VMs killed. 1367 comparisons of volumes, container layers, images and containers with a model, no difference, and no file left.
* `tests/test_docker.py`: 28 runs of 16 tests with real containers, on the prepared snapshot and on cold boots with 1 and 4 vCPUs.

## Version 0.13.0

New: the files of snapshots and templates contain no discarded blocks, levels keep only what differs, and `savepoint_memory_bytes` and `savepoint_disk_bytes` in `info`. Guest agent and kernel are those of 0.11.0, and all snapshots and checkpoints since then stay valid. `make` is enough to update.

**Levels** (`python3 -I bench/levels.py OLD NEW OUT.json`), both versions in turns, every rollback checked:

| p50 in ms, 0.12.0 / 0.13.0 | alpine, 1 vCPU | ubuntu, 4 vCPU, 1 GiB |
|---|---|---|
| savepoint | 0.14 / 0.12 | 0.33 / 0.23 |
| first write after it | 0.48 / 0.71 | 0.65 / 0.93 |
| then exec | 0.44 / 0.58 | 0.85 / 0.98 |
| second savepoint | 0.15 / 0.13 | 0.30 / 0.25 |
| release | 0.65 / 0.04 | 1.24 / 0.05 |
| rollback | 1.05 / 0.56 | 1.62 / 0.97 |
| exec after rollback | 0.55 / 0.41 | 2.22 / 1.58 |
| trial of true | 1.74 / 1.31 | 3.06 / 2.26 |
| group of true, kept | 0.80 / 0.90 | 1.41 / 1.52 |
| group of true, undone | 1.71 / 1.30 | 2.86 / 2.29 |
| 16 levels with a write in each, all rolled back | 18.2 / 18.8 | 27.4 / 26.6 |
| 64 MiB of RAM written, no level | 10.4 / 10.1 | 13.5 / 13.2 |
| the same after a savepoint | 23.3 / 18.1 | 27.1 / 23.9 |
| rollback of that | 1.01 / 1.63 | 1.53 / 2.32 |
| 64 MiB of disk written after a savepoint | 50.5 / 53.3 | 36.3 / 37.7 |
| rollback of that disk | 2.89 / 1.68 | 3.52 / 2.54 |
| CPU, us per savepoint, exec and rollback | 1725 / 1375 | 3725 / 2650 |

| MiB per VM for 16 levels with, in each, | 0.12.0 | 0.13.0 | of this in `savepoint_memory_bytes` | `savepoint_disk_bytes` |
|---|---|---|---|---|
| nothing but one command | 24.5 | 8.5 | 4.2 | 0.0 |
| 4 MiB in RAM, the same in every level | 102.6 | 22.1 | 11.4 | 0.0 |
| 4 MiB on disk, the same in every level | 86.9 | 25.0 | 11.4 | 6.7 |
| 4 MiB in RAM, different in every level | 96.1 | 78.1 | 69.9 | 0.0 |

* Memory is the change of the whole system, median of three rounds with six VMs, and includes what the commands themselves use. 0.12.0 did not say what its levels took.
* **What it costs**: the first small write after a savepoint and the command after that together take 0.3 to 0.4 ms longer, because the guest stops at every page that it writes for the first time. Going back to 64 MiB of changed RAM takes 0.6 to 0.8 ms longer, because that is copied, and 64 MiB of new data on disk 4 to 6% longer, because it is looked up. An atomic group that is kept takes about 0.1 ms longer. Everything else is as fast or faster.
* The content of RAM after going back was compared with a full copy made at the savepoint, in a build altered to do so: byte for byte the same in over 9000 cases with 1 to 8 vCPUs and random load.

**Exports** of `ubuntu` with much changed disk (`python3 -I bench/exports.py OLD NEW OUT.json`), median of 4, every branch checked:

| ms, 0.12.0 / 0.13.0 | template | snapshot | first result of a new branch | restore | MiB claimed on the drive |
|---|---|---|---|---|---|
| 256 MiB, nothing discarded | 63.6 / 64.1 | 51.9 / 52.7 | 12.6 / 11.4 | 5.3 / 7.5 | 258 / 256 |
| 256 MiB, and one version of it discarded | 99.3 / 99.5 | 52.7 / 52.7 | 11.6 / 11.5 | 7.4 / 7.6 | 514 / 256 |
| 256 MiB, and three versions discarded | 63.2 / 52.5 | 82.0 / 78.0 | 14.0 / 17.6 | 9.7 / 9.5 | 257 / 257 |
| 256 MiB, every other block replaced once | 81.5 / 73.6 | 54.4 / 88.0 | 12.3 / 18.6 | 8.5 / 8.7 | 386 / 256 |
| 24 MiB, and three versions discarded | 16.0 / 14.5 | 22.0 / 20.6 | 16.7 / 16.5 | 4.0 / 4.1 | 25 / 25 |

* 0.12.0 left everything that was discarded in these files. That is where its larger numbers in the last column come from; with three versions it happened to copy.
* Ordinary commands, cold starts, starts from a snapshot and memory after idling differ from 0.12.0 by 1% or less, warm commands on ubuntu by 4% (`bench/compare.py`).
* **Stress** (`python3 -I bench/savepoints_stress.py 45 OUT.json`): 17285 savepoints, 10742 rollbacks, 3925 releases, 2295 atomic groups, 2257 trials and 3721 branches in 651 VMs, 263 of them killed in the middle of rollbacks. Nothing differed from the model, and no file was left.
* `tests/test_exports.py` searches the files of snapshots, templates and branches for marked versions of a file of 40 MiB: with deep and released stacks, rolled back groups, every other block replaced, several block files, and files from before 0.13.0. With 0.12.0 all of its 9 runs fail.

## Version 0.12.0

New: savepoints, `savepoint_depth` in `info`, and going back in half the time. Guest agent and kernel are those of 0.11.0, and all its snapshots and checkpoints stay valid. `make` is enough to update.

`python3 -I bench/savepoints.py OUT.json`, p50 / p95 in ms as seen by the client, every rollback checked, other programs running:

| | alpine, 1 vCPU | ubuntu, 1 vCPU | ubuntu, 4 vCPU |
|---|---|---|---|
| **`savepoint`**, first level | 0.18 / 0.28 | 0.18 / 0.26 | 0.28 / 0.45 |
| the same, 16th level | 0.13 / 0.17 | 0.13 / 0.17 | 0.28 / 0.45 |
| **`rollback`**, first level | 0.66 / 0.83 | 0.64 / 0.69 | 0.98 / 1.21 |
| the same, 16th level | 0.56 / 0.69 | 0.56 / 0.63 | 0.92 / 1.19 |
| `release`, 16th level | 0.05 / 0.06 | 0.04 / 0.06 | 0.06 / 0.11 |
| first `exec` after a rollback | 0.39 / 0.47 | 0.45 / 0.49 | 0.65 / 0.79 |
| `trial` of `true` above 15 levels | 1.22 / 1.42 | 1.33 / 1.71 | 1.97 / 2.23 |
| savepoint, write, exec, rollback | 1.50 / 1.78 | 3.02 / 3.76 | 3.85 / 4.56 |
| savepoint, write, exec, release | 1.13 / 1.36 | 2.60 / 3.20 | 3.23 / 3.56 |
| 16 levels with a write in each, all rolled back and checked | 16.8 / 17.9 | 22.1 / 26.1 | 24.6 / 26.9 |
| rollback of 64 MiB changed in RAM | 1.88 / 1.99 | 2.43 / 2.61 | 2.64 / 2.79 |
| rollback of 64 MiB written to disk | 2.72 / 3.02 | 3.90 / 3.99 | 3.77 / 3.86 |
| CPU time per savepoint and rollback, us | 580 | 693 | 1373 |
| CPU time per savepoint and release, us | 100 | 133 | 300 |

* **Neither a savepoint nor a rollback gets slower with depth.** Idle with 15 levels, the VMM used at most one 10 ms tick of CPU time in 5 s.
* **Going back**, 0.11.0 and 0.12.0 in turns (`bench/marks.py`, p50 in ms): `rewind` from 2.24 to 0.97 (alpine), 2.31 to 1.08 (ubuntu) and 2.81 to 1.58 (4 vCPUs, 128 MiB in use), after 32 MiB of writes.
  `trial` of `true` from 2.45 to 1.22 and with 4 vCPUs from 3.13 to 1.96, an undone group from 2.55 to 1.28 and from 3.24 to 1.98. A mark takes about 0.02 ms longer. The first writes after a mark took 4% longer over five series of 45, with a spread of 20 to 33 ms in both builds.
* Ordinary commands, cold starts and starts from a snapshot differ from 0.11.0 by 1% or less (`bench/compare.py`). The last figure there, memory after idling, has 4 runs and varies too much to mean anything.

Memory that 16 levels need, in MiB per VM, as the change of the whole system with 12 VMs and five rounds. Other programs change it as well, hence the spread:

| one command in each level, with | median | range |
|---|---|---|
| a small file written in each | 28.3 | 1.2 to 57.2 |
| the same 4 MiB in RAM written again in each | 85.3 | -28.3 to 97.4 |
| nothing in them | 23.5 | -12.2 to 68.7 |
| 4 MiB of new data in RAM in each | 126.4 | 98.3 to 213 |

* A level with one small command costs about 1.6 MiB, and one that rewrites 4 MiB costs these 4 MiB again, the same content or not.
* **The interrupt controller** is not loaded as a whole any more. A build altered to compare Apple's complete state before the first instruction after going back with that at the savepoint found no difference in over 18000 cases with 1 to 8 vCPUs, some 800 with an interrupt of a device waiting.
  A first version did differ: it enabled interrupts before the controller, and one that was waiting then never reached a vCPU, which hung guests with three or more.
* **Stress** (`python3 -I bench/savepoints_stress.py 45 OUT.json`): random changes to disk, RAM, interpreter, processes, connections and terminal in 8 VMs at a time against a model: 17804 savepoints, 11119 rollbacks, 4030 releases, 2381 atomic groups, 2344 trials, 3821 branches,
  5982 requests that had to be refused, 261 of 666 VMs killed in the middle of rollbacks. Nothing differed, and no file was left.
* `tests/test_savepoints.py` has the tests. In a build altered to fail at any one step, a savepoint that fails changed nothing, and neither did a rollback that fails before the switch; five kinds of failure after it each ended the process without another reply.

## Version 0.11.0

New: TCP to servers in the guest, and `loopback` in `info`. The guest agent has changed, the kernel has not: after `make`, run `build/bloodbox snapshot IMAGE` for each prepared snapshot. Older snapshots and checkpoints keep working, without loopback.

`python3 -I bench/loopback.py OUT.json`, servers in Python with a thread per connection, p50 / p95 in ms as seen by the client, methods in random order, every output checked, machine otherwise in light use:

| | 1 vCPU | 4 vCPU |
|---|---|---|
| **`stream`: one byte to an echo server and back** | 0.032 / 0.175 | 0.057 / 0.098 |
| the same through the pipes of a live process | 0.032 / 0.037 | 0.050 / 0.064 |
| **`tcp`: connect, one byte and back, close** | 0.057 / 0.076 | 0.081 / 0.122 |
| `wait_port`, somebody listens | 0.050 / 0.059 | 0.036 / 0.056 |
| `connect` and `disconnect` | 0.078 / 0.088 | 0.067 / 0.090 |
| a byte to a server that answers with two small writes | 0.032 / 0.059 | 0.035 / 0.064 |
| the exchange of `tcp` by a new `python3` with `exec` | 37.1 / 37.2 | 37.3 / 37.8 |
| rewind with open connections, first byte back | 2.15 / 2.32 | 2.30 / 2.54 |
| new branch with open connections, first byte back | 8.9 / 9.2 | 8.9 / 9.1 |
| 16 MiB out of a server, MiB/s | 471 | 493 |
| 16 MiB into a server, MiB/s | 452 | 455 |
| CPU time per `stream` of a byte, us | 28.0 | 46.0 |
| CPU time per `tcp` of a byte, us | 50.0 | 82.0 |
| CPU of a `wait_port` that finds nobody, ms per second | 8.0 | 12.0 |

* **A `tcp` exchange takes 0.06 to 0.08 ms**, over 400 times less than starting a Python client for it, and an open connection is as fast as a pipe.
* CPU time is that of the whole VMM process with the guest and its server, from `ps` in ticks of 10 ms. With 16 open connections and nothing to do it was at most one tick in 8 s, and none for a `stream` that waited 5 s. 14 more connections, each with a thread of the server, changed the footprint of the VMM by less than 1 MiB.
* 40000 exchanges in a row with one port, without a pause: none failed, about 18400 per second. The ports of finished connections are used again after a second.
* Bulk rates are from 4 runs each and rough.
* Ordinary commands, cold starts and starts from a snapshot differ from 0.10.0 by 2% or less (`bench/compare.py`).
* **Stress** (`python3 -I bench/loopback_stress.py 45 OUT.json`): random connections, exchanges, marks, branches and kills in 8 VMs at a time against a model of every byte still to come: 8479 connections with 37696 requests and 13427 exchanges in 952 VMs, 777 MiB out and 395 MiB in through connections, 4410 rewinds,
  3631 branches, 1505 connections reset by their server, 6795 requests out of time, 287 VMs killed in the middle of one. Nothing differed, and no file was left. An earlier run found that a connection of the agent could keep a server from starting; that is what `SO_REUSEADDR` is for.
* `tests/test_loopback.py` has the tests. An agent altered to lie about connections in 32 ways ended the VM with a protocol error each time.

## Version 0.10.0

New: the terminal, and `pty` in `info`. Syntax errors no longer end a shell, and a shell that a trap ends before it gets to a cell is not mistaken for one that has evaluated it. The guest agent has changed, the kernel has not: after `make`, run `build/bloodbox snapshot IMAGE` for each prepared snapshot.
Older snapshots and checkpoints keep working, without a terminal and with the behaviour of cells that they had.

`python3 -I bench/terminal.py OUT.json`, p50 / p95 in ms as seen by the client, methods in random order, every output checked, machine otherwise in light use:

| | alpine | alpine, 4 vCPU | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|---|
| `exec` of `echo` | 0.11 / 0.12 | 0.12 / 0.14 | 0.12 / 0.15 | 0.15 / 0.17 |
| **`term_open` of `echo`, output, `term_close`** | 0.14 / 0.16 | 0.16 / 0.18 | 0.15 / 0.18 | 0.18 / 0.20 |
| `process_start` of `echo`, output, `process_close` | 0.15 / 0.17 | 0.15 / 0.16 | 0.15 / 0.17 | 0.17 / 0.19 |
| **one key to `cat` in the terminal and back** | 0.032 / 0.035 | 0.039 / 0.044 | 0.032 / 0.035 | 0.047 / 0.054 |
| one byte to `cat` as a live process and back | 0.034 / 0.037 | 0.040 / 0.044 | 0.027 / 0.033 | 0.040 / 0.045 |
| **`echo` typed into the shell of the terminal** | 0.033 / 0.041 | 0.045 / 0.054 | 0.049 / 0.066 | 0.041 / 0.049 |
| `echo` in a shell cell | 0.049 / 0.056 | 0.053 / 0.061 | 0.046 / 0.062 | 0.055 / 0.060 |
| rewind with an open terminal, first key | 1.96 / 2.12 | 2.23 / 2.35 | 3.10 / 3.20 | 3.08 / 3.21 |
| new branch with an open terminal, first key | 9.2 / 9.4 | 9.3 / 9.7 | 9.2 / 9.3 | 8.9 / 9.2 |
| 32 MiB out of the terminal, MiB/s | 231 | 233 | 387 | 187 |
| 32 MiB out of a live process, MiB/s | 157 | 161 | 236 | 224 |
| 4 MiB into the terminal, MiB/s | 115 | 85 | 148 | 78 |

* **A key takes 0.03 to 0.05 ms** to the program and back, the same as through the pipes of a live process. A command typed into an open shell is two to four times faster than an `exec` of it.
* Large output varies with how the program and the reader meet: with 4 vCPUs a request finds less at a time, so there are more of them. Few runs (4), so these rates are rough.
* The sign that a shell gives before it evaluates a cell costs about 2 us of 41 with one vCPU, and nothing that could be measured with four.
* Ordinary commands, cold starts and starts from a snapshot differ from 0.9.0 by 1% or less (`bench/compare.py`). The last figure there, memory of the whole system after idling, says 44 instead of 26 MiB from 4 runs. That is an artifact: it always measures the old version first, and 0.9.0 had 47 MiB when it was the new one. The footprint of 16 processes each in random order was 12.0 MiB for both.
* **Stress** (`python3 -I bench/terminal_stress.py 45 OUT.json`): random terminals, input, sizes, marks, branches and kills in 8 VMs at a time against a model of every byte still to come: 9352 terminals in 731 VMs, 47665 requests with 176 MiB out and 69 MiB in, 3725 rewinds, 3148 branches,
  5687 refused requests, 219 VMs killed in the middle of one. Nothing differed, and no file was left. `bench/cells_stress.py`, now with syntax errors: 7753 cells, 2580 groups, 1716 trials, no difference.
* `tests/test_terminal.py` has the tests. An agent altered to lie about the terminal in 18 ways ended the VM with a protocol error each time.

## Version 0.9.0

New: cells in resident interpreters, also as steps and trials, and `resident_cells` in `info`. The guest agent has changed, the kernel has not: after `make`, run `build/bloodbox snapshot IMAGE` for each prepared snapshot. Older snapshots and checkpoints keep working, without cells.

`python3 -I bench/cells.py OUT.json`, p50 / p95 in ms as seen by the client, methods in random order, every output checked, machine otherwise in light use. A small calculation:

| | alpine | ubuntu | ubuntu, 4 vCPU | python | python, 4 vCPU | node | node, 4 vCPU |
|---|---|---|---|---|---|---|---|
| a fresh process | 0.12 / 0.21 | 0.13 / 0.14 | 0.15 / 0.17 | 6.82 / 6.91 | 6.92 / 7.05 | 9.35 / 9.97 | 9.28 / 10.35 |
| **a cell** | 0.04 / 0.06 | 0.04 / 0.05 | 0.06 / 0.07 | 0.04 / 0.10 | 0.07 / 0.11 | 0.05 / 0.14 | 0.07 / 0.14 |
| a forked cell | 0.08 / 0.19 | 0.08 / 0.09 | 0.12 / 0.14 | 0.29 / 0.33 | 0.33 / 0.43 | - | - |
| ten fresh processes in one `run_steps` | 0.89 / 1.70 | 0.98 / 1.21 | 1.22 / 1.29 | 66.7 / 67.5 | 67.9 / 68.5 | 94.1 / 104.3 | 95.0 / 98.5 |
| ten cells in one `run_steps` | 0.17 / 0.25 | 0.15 / 0.16 | 0.26 / 0.27 | 0.25 / 0.27 | 0.40 / 0.44 | 0.28 / 1.11 | 0.42 / 0.47 |
| first cell, with the start of the interpreter | 0.13 / 0.43 | 0.14 / 0.16 | 0.16 / 0.19 | 6.06 / 6.40 | 6.13 / 7.07 | 9.18 / 10.58 | 9.79 / 11.84 |

The same with data: 2000 records are read from a file, then a question about them is answered.

| | alpine | ubuntu | ubuntu, 4 vCPU | python | python, 4 vCPU | node | node, 4 vCPU |
|---|---|---|---|---|---|---|---|
| fresh process, loads and answers | 10.9 / 11.5 | 4.47 / 4.56 | 4.48 / 4.57 | 34.0 / 34.4 | 34.8 / 36.5 | 9.95 / 10.74 | 9.87 / 11.01 |
| load once, in a cell (one run) | 12.8 / 12.8 | 3.59 / 3.59 | 3.65 / 3.65 | 27.1 / 27.1 | 28.0 / 28.0 | 0.57 / 0.57 | 0.57 / 0.57 |
| **cell, answers** | 1.20 / 1.30 | 0.78 / 0.82 | 0.79 / 0.81 | 0.23 / 0.32 | 0.25 / 0.34 | 0.19 / 0.24 | 0.17 / 0.20 |
| forked cell | 1.25 / 1.31 | 0.83 / 0.86 | 0.88 / 0.89 | 0.58 / 0.69 | 0.68 / 0.84 | - | - |
| trial of a fresh process | 13.9 / 14.1 | 7.52 / 7.67 | 8.36 / 8.86 | 40.5 / 41.1 | 45.0 / 45.6 | 21.6 / 22.8 | 26.5 / 28.2 |
| trial of a cell | 3.80 / 3.92 | 3.28 / 3.71 | 3.96 / 4.24 | 3.80 / 3.91 | 4.78 / 5.03 | 5.15 / 5.47 | 5.64 / 6.52 |
| trial of a cell, `to_mark` | 3.27 / 3.40 | 2.78 / 2.86 | 3.17 / 3.32 | 3.00 / 3.17 | 3.60 / 3.77 | 3.67 / 3.72 | 3.69 / 3.88 |
| new branch, fresh process | 20.7 / 20.9 | 14.2 / 14.3 | 14.8 / 15.1 | 48.7 / 49.1 | 48.0 / 48.4 | 25.2 / 25.6 | 26.8 / 27.3 |
| new branch, the interpreter in it | 10.6 / 10.7 | 10.2 / 10.7 | 10.4 / 10.7 | 11.2 / 12.0 | 10.8 / 11.1 | 11.3 / 11.7 | 11.1 / 11.3 |

* **A cell takes 0.04 to 0.07 ms.** That is a third to two fifths of a fresh shell, and some 100 to 200 times less than a new Python or Node. A forked cell costs 0.04 to 0.06 ms more in a shell and 0.2 to 0.3 ms more in Python, for the copy.
* **State pays most.** With the data loaded, a question takes 0.24 ms in Python instead of 34, and 0.19 in Node instead of 10. In a branch of a VM whose interpreter is ready the first answer is there after 10 to 11 ms, the time that any branch takes to start.
* **Trials of cells cost the same as trials of commands**: 3 to 6 ms, nearly all of it for the way back and for mapping memory again. Where a copy of the interpreter is enough, a forked cell is several times faster, but it does not undo changes to files.
* The first cell of Python took 68 ms at first: the official images come without compiled modules, and the module `traceback` alone needed 60. It is now loaded when a cell raises something, so the first exception takes that long, and every one in a forked cell unless `traceback` was imported before.
* A new interpreter takes this much memory in the guest, resident and private: shell 1.2 and 0.1 MiB, Python 9.6 and 4.4, Node 43 and 8.6.
* Ordinary commands, cold starts and starts from a snapshot differ from 0.8.0 by about 1% or less (`bench/compare.py`). Its last figure, the memory of the whole system after idling, had 4 runs and says 47 instead of 26 MiB; the footprint of the processes themselves, 15 each, was 56 (46 to 63) against 52 (43 to 66) MiB, so no difference can be claimed.
* **Stress** (`python3 -I bench/cells_stress.py 45 OUT.json`): random cells, groups, trials, marks, branches, kills and time limits in 8 VMs at a time against a model of the variable, background jobs, a file and a live process: 7633 cells, 2512 groups with 5763 steps, 1661 trials,
  538 rewinds and 383 branches in 241 VMs, 207 cells out of time and 70 VMs killed in the middle of one. Nothing differed, and no file was left.
* `tests/test_cells.py` has the tests. An interpreter killed right before a cell was reported as such in 960 of 960 tries, and the cell had never run. An agent altered to lie in 22 ways ended the VM with a protocol error each time.

## Version 0.8.0

New: `run_steps`, `run_steps` in `info`, and faster replacing of files on disposable disks. The guest agent has changed, the kernel has not: after `make`, run `build/bloodbox snapshot IMAGE` for each prepared snapshot. Older snapshots and checkpoints keep working, without the two new things.

`python3 -I bench/steps.py OUT.json 0.7.0=OLD 0.8.0=NEW`, p50 / p95 in ms for all steps together, 250 rounds in random order, every output checked, machine otherwise in light use:

| 8 steps: write and read | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| 0.7.0: one request each | 0.53 / 0.58 | 0.54 / 0.61 | 0.56 / 0.65 |
| 0.7.0: pipelined | 0.50 / 0.54 | 0.50 / 0.54 | 0.52 / 0.60 |
| one request each | 0.41 / 0.44 | 0.41 / 0.45 | 0.43 / 0.48 |
| pipelined | 0.38 / 0.40 | 0.37 / 0.41 | 0.39 / 0.43 |
| run_steps, atomic false | 0.23 / 0.25 | 0.24 / 0.26 | 0.25 / 0.27 |
| mark, one request each, unmark | 0.86 / 0.99 | 0.90 / 1.01 | 1.10 / 1.26 |
| run_steps, atomic | 0.64 / 0.77 | 0.66 / 0.76 | 0.84 / 1.00 |

| 64 steps: write and read | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| 0.7.0: one request each | 4.08 / 4.37 | 4.22 / 5.81 | 4.45 / 4.68 |
| 0.7.0: pipelined | 3.75 / 3.93 | 3.82 / 4.98 | 3.82 / 4.02 |
| one request each | 3.13 / 3.48 | 3.25 / 4.53 | 3.17 / 3.40 |
| pipelined | 2.85 / 3.17 | 2.88 / 3.63 | 2.88 / 3.08 |
| run_steps, atomic false | 1.58 / 1.61 | 1.62 / 1.81 | 1.59 / 1.63 |
| mark, one request each, unmark | 3.94 / 4.29 | 4.09 / 5.62 | 4.14 / 4.38 |
| run_steps, atomic | 2.22 / 2.43 | 2.35 / 2.91 | 2.38 / 2.63 |

| 6 steps: repair a script | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| 0.7.0: one request each | 0.83 / 0.88 | 1.21 / 1.74 | 1.37 / 1.59 |
| 0.7.0: pipelined | 0.80 / 0.84 | 1.16 / 1.59 | 1.31 / 1.49 |
| one request each | 0.76 / 0.79 | 1.11 / 1.58 | 1.24 / 1.46 |
| pipelined | 0.73 / 0.78 | 1.07 / 1.43 | 1.20 / 1.34 |
| run_steps, atomic false | 0.60 / 0.64 | 0.94 / 1.32 | 1.08 / 1.29 |
| mark, one request each, unmark | 1.76 / 1.92 | 2.67 / 3.86 | 3.34 / 4.23 |
| run_steps, atomic | 1.60 / 1.76 | 2.46 / 3.39 | 3.11 / 3.91 |

| 12 steps: look around, change, test | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| 0.7.0: one request each | 0.91 / 0.99 | 1.21 / 1.38 | 1.57 / 1.83 |
| 0.7.0: pipelined | 0.83 / 0.89 | 1.12 / 1.32 | 1.41 / 1.58 |
| one request each | 0.86 / 0.93 | 1.14 / 1.30 | 1.42 / 1.64 |
| pipelined | 0.79 / 0.86 | 1.07 / 1.23 | 1.28 / 1.44 |
| run_steps, atomic false | 0.55 / 0.62 | 0.83 / 0.95 | 1.08 / 1.26 |
| mark, one request each, unmark | 1.90 / 2.21 | 2.72 / 3.00 | 4.14 / 4.68 |
| run_steps, atomic | 1.56 / 1.83 | 2.32 / 2.63 | 3.77 / 4.24 |

| 1 step: a command | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| 0.7.0: one request each | 0.14 / 0.17 | 0.18 / 0.21 | 0.23 / 0.29 |
| 0.7.0: pipelined | 0.14 / 0.17 | 0.18 / 0.22 | 0.23 / 0.28 |
| one request each | 0.13 / 0.17 | 0.17 / 0.21 | 0.22 / 0.27 |
| pipelined | 0.13 / 0.17 | 0.17 / 0.21 | 0.22 / 0.27 |
| run_steps, atomic false | 0.14 / 0.17 | 0.17 / 0.21 | 0.22 / 0.27 |
| mark, one request each, unmark | 0.81 / 1.04 | 0.99 / 1.24 | 1.58 / 1.92 |
| run_steps, atomic | 0.80 / 1.04 | 0.98 / 1.23 | 1.55 / 1.83 |

* **Without rollback a group is the fastest way in every mixed case**: 8 writes and reads take 0.23 ms instead of 0.41 as single requests, 64 take 1.6 instead of 3.1 to 3.2. Where commands do most of the work, the gain is smaller: 13 to 21% for the repair. For one step there is none.
* **The default, `atomic`, has a price**: setting the rollback point, and copying each page of memory that is written for the first time afterwards. It is faster than `mark`, the same requests and `unmark`, which give the same safety, but the two groups with commands take 1.8 to 2.6 times as long as
  single requests without any rollback, 8 file steps 1.6 to 2 times, and a single command 6 to 7 times. With 64 file steps it is faster than those too. When a failure may leave its traces, pass `atomic:false`.
* **Replacing a file** in a group (alpine, measured apart) took 71 us before `noauto_da_alloc` and 40 us after, with 0.13 instead of 3.1 VM exits; a command like `echo x > f` 111 and 79 us. This is most of the difference between 0.7.0 and 0.8.0 for single requests. New files are not affected (20 us). A read of a small file is 1 to 2 us, once in the guest.
* Ordinary commands, cold starts and starts from a snapshot differ from 0.7.0 by 1% or less (`bench/compare.py`). The figure for memory after idling, 26 instead of 42 MiB from 4 runs, was probably chance: see 0.9.0.
* **Stress** (`python3 -I bench/steps_stress.py 45 OUT.json`): random groups in four pairs of VMs at the same time, the second VM of each pair doing the same as single requests: 2416 groups with 14073 steps, 926 rolled back, 71 out of time, 128 refused, 27 VMs killed in the middle of a group. All results, files, modes and
  unread pipes of a live process were the same, and no file was left.
* `tests/test_steps.py` has the tests. An agent altered to lie in 19 ways about lengths, totals, flags, codes and the number of steps ended the VM with a protocol error each time.

## Version 0.7.0

New: trials and private templates, `elapsed_us` of `rewind`, and `state`, `trial` and `templates` in `info`. Guest kernel and agent are those of 0.6.0, and all its snapshots stay valid. `make` is enough to update.

`python3 -I bench/templates.py OUT.json OLD`, p50 / p95 in ms, 1 vCPU unless noted, alternatives taking turns in the same VM:

| | alpine | ubuntu | ubuntu, 4 vCPU | alpine, 64 MiB in /tmp | alpine, 64 MiB on disk |
|---|---|---|---|---|---|
| make a template | 3.0 / 3.1 | 4.0 / 16.6 | 4.3 / 4.6 | 7.5 / 10.5 | 7.7 / 17.9 |
| make a named snapshot | 7.9 / 8.2 | 9.8 / 10.3 | 11.1 / 13.2 | 19.2 / 30.1 | 19.1 / 28.4 |
| branch from a template to first result | 10.1 / 11.2 | 12.3 / 14.7 | 14.1 / 14.7 | 10.1 / 10.6 | 9.7 / 9.9 |
| branch from a named snapshot to first result | 10.0 / 11.9 | 12.0 / 12.7 | 12.8 / 13.4 | 9.7 / 12.0 | 9.7 / 11.9 |
| fork: template, branch, first result | 13.2 / 14.2 | 16.5 / 28.9 | 18.3 / 19.3 | 17.8 / 20.0 | 17.4 / 27.9 |
| fork: named snapshot, branch, first result, delete | 18.2 / 20.4 | 22.3 / 23.3 | 24.3 / 26.4 | 30.9 / 40.0 | 28.9 / 38.6 |
| rewind to the template | 2.1 / 2.6 | 2.2 / 2.4 | 2.6 / 2.9 | 2.4 / 2.7 | 2.3 / 2.5 |

Making a template takes less than half the time of a named snapshot: it is not flushed to the drive and does not need the complete interrupt controller state. Starting from either is the same work and takes the same time.

One command that changes a file, undone (408 each):

| | alpine | ubuntu | ubuntu, 4 vCPU |
|---|---|---|---|
| `trial` | 3.42 / 3.82 | 8.15 / 9.14 | 9.79 / 11.11 |
| `mark`, `exec`, `rewind`, `unmark` | 3.43 / 3.89 | 8.24 / 9.23 | 9.85 / 11.52 |
| `exec_many` with `dry_run` | 3.42 / 3.92 | 8.18 / 9.26 | 9.91 / 11.03 |
| `trial` with `to_mark` | 3.08 / 3.42 | 6.95 / 7.73 | 8.58 / 9.55 |
| `exec`, `rewind` | 3.08 / 3.39 | 6.92 / 7.65 | 8.58 / 9.76 |
| the command alone, not undone | 0.20 / 1.12 | 0.60 / 4.34 | 0.64 / 5.52 |

A trial is one request instead of four and cannot be forgotten halfway, but it is not faster: the work is the same. `to_mark` saves 0.3 to 1.2 ms. Going back itself takes about 2 ms. The rest of the difference to the command alone is the first
command afterwards, which has to map the memory it uses again.

**Memory** (`memory`, 5 rounds in turns): 12 VMs read the same 96 MiB in /tmp and write 4 MiB of their own. MiB per VM, change of the whole system:

| | private, p50 (min to max) | footprint of one process | seconds for all 12 |
|---|---|---|---|
| branches of a template | 17 (-19 to 48) | 16 | 2.9 |
| each prepares the data itself | 129 (26 to 171) | 121 | 6.1 |

The figures for the whole system vary because other programs were running. The files of the template, about as large as the memory in use, are in the file cache once for all branches and are not included.

* Ordinary commands (alpine 0.11 ms, ubuntu 0.13 ms) and cold starts (alpine 10.6 against 10.6 ms, ubuntu 11.2 against 11.0 ms) take as long as with 0.6.0.
* **Stress** (`python3 -I bench/template_stress.py 45 OUT.json`): four trees of up to six VMs at the same time, alpine and ubuntu with 1 and 4 vCPUs, each VM with files, live processes and a model. 19446 steps with 530 templates, 1271 branches, 3121 trials, 1721 rewinds and 361 VMs killed while making a template, without a difference from the model.
  Of the VMs killed while making a template, some had already sent it and then it was complete, the others had sent nothing. No file was left.
* `tests/test_templates.py` has the tests, among them 19 wrong sets of descriptors, 16 wrong sockets and 12 SIGKILLs during `template`.

## Version 0.6.0

New: live processes. The guest kernel now has cgroups without controllers, so `make setup` rebuilds it, and `make setup` and `make dev-images` renew the prepared snapshots. Also new: a command can open its own `/dev/stdout` and `/dev/stderr`
by name (`echo x > /dev/stderr`), which used to fail with "permission denied" because the pipes belonged to root.

**Cost for everybody else** (`python3 -I bench/processes.py OUT.json OLD NEW`): p50 / p95 in microseconds, 500 each, 1 vCPU, from the prepared snapshot, one VM per column, columns taking turns:

| `printf ready` | 0.5.2 | 0.6.0 | after 8 were closed | next to 1 idle process | next to 8 |
|---|---|---|---|---|---|
| alpine | 105.5 / 122.7 | 104.6 / 121.7 | 107.0 / 120.2 | 100.3 / 117.8 | 101.4 / 119.7 |
| ubuntu | 126.8 / 163.1 | 125.6 / 142.5 | 127.2 / 145.4 | 122.3 / 144.9 | 123.4 / 148.5 |

* A cold VM with first result ([`first-use-0.5.2-0.6.0.json`](first-use-0.5.2-0.6.0.json), 40 each) is within 0.1 ms of 0.5.2 for all five images, with the same number of VM exits and the same footprint within 0.1 MiB. After 100 commands the VM process has 14.6 MiB with 0.5.2, 14.8 with 0.6.0, and 17.0 with eight idle `cat`.
* Rewind, p50: 1.77 ms with 0.5.2, 1.78 ms with 0.6.0, 1.81 ms (alpine) and 1.91 ms (ubuntu) with eight live processes. A mark takes 0.08 ms in all cases.
* A process that uses the CPU all the time shares it: on one vCPU the p99 of ordinary commands rises from 0.2 to 8 ms, with four there is no difference.

**Live processes**, p50 / p95 in microseconds:

| | live process | new process per request |
|---|---|---|
| one line through `cat` and back, alpine | 28.1 / 34.2 | 102.1 / 116.9 |
| the same, ubuntu | 32.3 / 38.9 | 418.9 / 454.4 |
| JSON request to a Python server, answer checked | 42.1 / 78.0 | 33099 / 33685 |

`process_start` takes 44 and 48, `process_close` 28 and 30 (alpine and ubuntu). 64 MiB through `cat` and back move at 111 MiB/s in both directions together, base64 and JSON on both sides included: use files for large data.

**Stress** (`python3 -I bench/process_stress.py 45 OUT.json`): alpine and ubuntu with 1 and 4 vCPUs at the same time, echo, endless counter, disk writer and forking tree in each, random commands, failures, timeouts, daemons, marks, rewinds, snapshots and pauses.
55386 steps with 5011 rewinds, 710 restores, 291 snapshots, 2455 groups rolled back and 1392 processes started: every byte of every stream (723 MiB) and every list of processes agreed with the model.

`tests/test_processes.py` has the native tests. `tests/sdk_processes.py` and `tests/sdk_processes.mjs` go through the shared clients next to `macos/`. An agent altered to lie in 20 ways about ids, slots, states, sizes and lists ended with a protocol error each time.

## Version 0.5.2

New: images with toolchains, a developer benchmark, and less read-ahead in the guest. The kernel had derived 8 MiB for the disk, so a program that touches a large file here and there loaded far more than it
used. Of 64 KiB to 8 MiB, 1 MiB was best. `python3 -I bench/first_use.py OUT.json OLD NEW`, cold VM to first checked result, 40 each:

| image | 0.5.1 | 0.5.2 | footprint then |
|---|---|---|---|
| alpine | 10.5 ms | 10.4 ms | 18.7 -> 18.6 MiB |
| ubuntu | 10.3 ms | 10.3 ms | 19.9 -> 19.7 MiB |
| python | 19.5 ms | 19.5 ms | 35.4 -> 35.2 MiB |
| node | 38.8 ms | 36.2 ms | 158.7 -> 130.1 MiB |
| gcc | 39.3 ms | 39.5 ms | 115.5 -> 111.2 MiB |

Sequential reads of 256 MiB stay at 8.4 to 8.5 GiB/s. Checkpoints of 0.5.x stay valid and keep the setting they were made with; `make setup` and `make dev-images` renew the prepared snapshots.

**Developer tasks** (`python3 -I bench/developer.py OUT.json`, which explains each column): write a program and run it, hash it, repair it, run it again, run it with other input. Python 3.14.11, Node.js 24.24.0, GCC 15.3.0,
3 blocks of 10 new VMs per row in random order, 1 vCPU, 256 MiB, uid 1000, every answer checked. p50 / p95 in ms; footprint in MiB after the task and after 2.5 s idle:

| | first result | five steps | warm command | five steps, warm | same, exec_many | rewind | teardown | footprint | idle |
|---|---|---|---|---|---|---|---|---|---|
| python, cold | 21.8 / 23.3 | 39.3 / 42.8 | 7.2 / 7.6 | 25.5 / 27.0 | 22.6 / 24.7 | 2.3 / 2.7 | 1.6 / 1.6 | 47 | 28 |
| python, snapshot | 21.0 / 22.5 | 38.3 / 45.1 | 7.2 / 7.8 | 25.2 / 27.0 | 22.8 / 23.5 | 2.5 / 2.7 | 1.6 / 1.6 | 35 | 22 |
| python, warmed | 19.3 / 22.4 | 35.4 / 41.7 | 7.2 / 8.4 | 25.2 / 32.5 | 22.8 / 25.3 | 2.4 / 2.8 | 1.6 / 1.6 | 14 | 16 |
| python, microsandbox | 237.4 / 258.4 | 296.6 / 355.2 | 17.4 / 19.9 | 73.5 / 90.9 |  |  | 65.9 / 67.3 | 93 | 94 |
| node, cold | 38.5 / 44.1 | 61.4 / 74.0 | 10.6 / 13.1 | 41.5 / 47.0 | 31.9 / 33.4 | 3.5 / 3.9 | 4.6 / 4.6 | 135 | 21 |
| node, snapshot | 37.3 / 39.2 | 60.2 / 65.7 | 10.4 / 11.8 | 41.9 / 46.4 | 32.3 / 34.6 | 3.5 / 3.8 | 4.6 / 4.6 | 123 | 53 |
| node, warmed | 26.0 / 28.0 | 48.4 / 52.9 | 10.5 / 12.3 | 41.1 / 46.9 | 32.6 / 36.3 | 3.2 / 3.8 | 1.6 / 4.7 | 22 | 25 |
| node, microsandbox | 257.0 / 277.3 | 351.5 / 389.6 | 21.9 / 54.6 | 125.1 / 162.4 |  |  | 66.2 / 70.6 | 171 | 325 |
| gcc, cold | 40.6 / 44.6 | 58.9 / 64.0 | 0.2 / 0.3 | 37.4 / 40.0 | 33.3 / 36.8 | 2.8 / 3.0 | 1.6 / 1.8 | 125 | 22 |
| gcc, snapshot | 40.4 / 47.2 | 58.3 / 65.5 | 0.2 / 0.3 | 37.0 / 42.1 | 33.1 / 35.8 | 2.9 / 3.2 | 1.6 / 1.6 | 113 | 49 |
| gcc, warmed | 29.9 / 32.0 | 46.4 / 49.8 | 0.2 / 0.3 | 36.0 / 39.0 | 33.2 / 36.2 | 2.7 / 2.9 | 1.6 / 2.7 | 19 | 22 |
| gcc, microsandbox | 266.3 / 338.4 | 386.3 / 474.9 | 10.3 / 14.5 | 108.6 / 148.8 |  |  | 65.8 / 78.5 | 161 | 163 |

* `first result` and `five steps` count from the start of the VM process, the others within a running VM. The warm command of gcc is the compiled program; the five steps compile twice.
* A warm command causes about a dozen VM exits. Its time is that of the toolchain, not of the VM. What a new VM adds is loading the toolchain into guest memory.
* `warmed` starts from a checkpoint saved after one run of the task. Making it took 66, 119 and 110 ms, the prepared snapshot of an image about 2.6 s once.
  Its footprint is small because unmodified memory is a shared mapping of the checkpoint file, which macOS counts as file cache and not as memory of the process.
* The images are built once: 8 s for python, 9 s for node and 25 s for gcc on this machine, downloads included.
* microsandbox 0.7.11 was already installed here (0.8.7 below is newer) and got the same layers through `msb load`, offline, in an own `MSB_HOME`. It is driven through its command line, one client process per command, whose bare
  start takes 4.8 ms; a client library would avoid that. Its /tmp is an overlay on disk, here it is a tmpfs, and it sets up more per sandbox. macOS may count guest pages twice in either footprint.
* `tests/cow_test.c` could write past its own buffer with 1 in about 24 random seeds and then abort; fixed. The disk code was not affected: `virtio.c` refuses requests beyond the end of the disk.
* The host's file cache was warm throughout, and other programs were running. Numbers from other hosts, such as Linux with KVM, are not comparable.

## Version 0.5.1

New: `capture` for single commands. Snapshots and checkpoints of 0.5.0 stay valid; `make setup` replaces the prepared snapshots so that they offer it too.

`python3 -I bench/exec_capture.py OUT.json OLD NEW`, p50 / p95 in microseconds unless a unit is given, 1 vCPU, one VM per column, columns taking turns:

| | 0.5.0 | 0.5.1 | capture head | tail | head_tail |
|---|---|---|---|---|---|
| alpine, shell builtin | 105.7 / 126.9 | 102.8 / 118.2 | 103.0 / 118.3 | 103.2 / 118.0 | 102.6 / 117.9 |
| alpine, cat with stdin | 101.6 / 140.4 | 99.8 / 131.2 | 99.0 / 130.2 | 99.6 / 129.6 | 100.0 / 128.0 |
| alpine, 20 KB of output | 137.2 / 165.0 | 135.1 / 153.5 | 135.7 / 155.8 | 141.1 / 160.0 | 138.7 / 160.7 |
| alpine, 64 MiB written, 16 KiB kept | 198.6 ms | 198.8 ms | 199.2 ms | 201.3 ms | 201.0 ms |
| alpine, 64 MiB written, 1024 KiB kept | 199.8 ms | 199.7 ms | 200.0 ms | 202.5 ms | 202.4 ms |
| alpine, process footprint after 205 commands | 56.0 MiB | 56.1 MiB | 54.1 MiB | 54.1 MiB | 54.1 MiB |
| ubuntu, shell builtin | 126.0 / 158.0 | 122.6 / 145.0 | 124.6 / 145.6 | 124.2 / 146.6 | 123.3 / 144.0 |
| ubuntu, cat with stdin | 448.6 / 536.0 | 441.6 / 506.9 | 442.8 / 503.5 | 443.2 / 515.4 | 440.8 / 519.0 |
| ubuntu, 20 KB of output | 147.9 / 182.3 | 145.5 / 175.8 | 146.1 / 171.0 | 151.1 / 174.5 | 149.0 / 172.5 |
| ubuntu, 64 MiB written, 16 KiB kept | 18.1 ms | 18.1 ms | 17.9 ms | 15.3 ms | 15.3 ms |
| ubuntu, 64 MiB written, 1024 KiB kept | 19.2 ms | 19.0 ms | 18.8 ms | 17.1 ms | 16.9 ms |
| ubuntu, process footprint after 205 commands | 57.7 MiB | 60.7 MiB | 58.8 MiB | 58.7 MiB | 58.7 MiB |

Existing requests cost the same; the few percent between the first two columns are not a promised gain. Keeping the end of 64 MiB takes as long as keeping the start, so there was nothing to optimize.
The footprint on Ubuntu depends on the prepared snapshot: with six fresh ones per version it was 56 to 61 MiB with 0.5.0 and 58 to 60 with 0.5.1.

Checked besides the tests: checkpoints of 0.5.0 under 0.5.1 and the reverse, the tests under the address and undefined behaviour sanitizers, 240 VMs whose agent was altered to send wrong sizes, counts and
states (each ended with a protocol error), and 45 s of `bench/soak.py` ([`soak-0.5.1.json`](soak-0.5.1.json)).

## Version 0.5.0

New: `exec_many`, faster marks, commands start without copying the agent's address space. Run `make setup` after updating: older snapshots are refused.

**Groups** (`python3 -I bench/exec_many.py OUT.json 0.4.0=OLD 0.5.0=NEW`), p50 in ms for all commands together, 1 vCPU. 4 vCPU and file commands are in the raw data:

| image, command, number | 0.4.0: one request each | one request each | pipelined | exec_many | exec_many, atomic | exec_many, dry_run |
|---|---|---|---|---|---|---|
| alpine, shell builtin, 1 | 0.14 | 0.13 | 0.13 | 0.13 | 0.68 | 2.55 |
| alpine, shell builtin, 5 | 0.60 | 0.58 | 0.55 | 0.44 | 1.31 | 3.05 |
| alpine, shell builtin, 20 | 2.40 | 2.27 | 2.16 | 1.59 | 3.11 | 4.95 |
| alpine, shell builtin, 128 | 15.00 | 14.14 | 13.54 | 9.81 | 15.59 | 17.02 |
| alpine, external program, 1 | 0.14 | 0.12 | 0.12 | 0.13 | 0.87 | 2.60 |
| alpine, external program, 5 | 0.59 | 0.56 | 0.54 | 0.42 | 1.54 | 3.15 |
| alpine, external program, 20 | 2.25 | 2.12 | 2.01 | 1.46 | 3.02 | 4.77 |
| alpine, external program, 128 | 13.70 | 13.22 | 12.57 | 8.81 | 14.44 | 15.95 |
| ubuntu, shell builtin, 1 | 0.17 | 0.15 | 0.15 | 0.15 | 0.81 | 2.71 |
| ubuntu, shell builtin, 5 | 0.75 | 0.70 | 0.67 | 0.55 | 1.59 | 3.36 |
| ubuntu, shell builtin, 20 | 2.92 | 2.77 | 2.65 | 2.00 | 3.92 | 5.61 |
| ubuntu, shell builtin, 128 | 17.60 | 16.94 | 16.37 | 12.23 | 19.02 | 20.07 |
| ubuntu, external program, 1 | 0.61 | 0.55 | 0.55 | 0.56 | 2.19 | 4.27 |
| ubuntu, external program, 5 | 2.50 | 2.36 | 2.35 | 2.19 | 4.28 | 6.27 |
| ubuntu, external program, 20 | 9.22 | 8.93 | 8.80 | 8.09 | 11.14 | 13.27 |
| ubuntu, external program, 128 | 56.29 | 54.37 | 52.99 | 50.41 | 56.30 | 57.89 |

`exec_many` without rollback costs the same as a single request for one command and saves about 30% for many short commands; where starting the program dominates, as with the Ubuntu tools, it
saves 5 to 10%. Rollback costs 0.5 to 2 ms for a small group: the mark itself is 0.2 ms, but every page that a step touches first is copied. Undoing costs 2 to 3 ms, more with 4 vCPUs.

**Marks** (`bench/marks.py`): `mark` takes 0.24 ms instead of 2.21, an undone attempt 6.76 instead of 8.99 ms. That the shorter way saves the same state was checked with a debug build that took Apple's complete
state at every mark and again after every rewind, before a vCPU ran: 10859 comparisons with 1 to 8 vCPUs, all identical.

**microsandbox 0.8.7** through its Python SDK (`bench/microsandbox_sdk.py`, which explains the setup), p50 / p95 / p99 in ms. Both have 1 vCPU, 256 MiB, uid 1000 and one client that
keeps its connection:

| | microsandbox | bloodbox, from snapshot |
|---|---|---|
| new sandbox to first result | 256.82 / 271.84 / 271.84 | 11.04 / 12.44 / 12.44 |
| one command: printf | 1.16 / 1.85 / 32.12 | 0.23 / 0.32 / 0.44 |
| one command: cat with stdin | 1.18 / 1.84 / 24.72 | 0.2 / 0.26 / 0.38 |
| five commands: write, read, test, patch, retest | 5.48 / 26.41 / 38.24 | 0.78 / 0.98 / 1.15 |
| 20 commands, one by one | 23.34 / 55.12 / 57.64 | 2.72 / 3.24 / 3.43 |
| fork to first result of the child | 346.63 / 374.24 / 374.24 | 22.15 / 37.34 / 37.34 |
| 20 commands, exec_many | | 1.8 / 2.19 / 2.33 |
| 20 commands, exec_many, atomic | | 3.68 / 4.27 / 5.91 |

microsandbox sets up more per sandbox: a virtual network device, a database record, an OCI image store. The fork row uses its default network, because fork refuses `Network.none()`. The memory samples
for microsandbox scatter between -64 and 150 MiB and say nothing.

**Endurance** (`bench/endurance.py 2000`): 2000 atomic groups in one VM, half of them undone, ran at 171 per second; the process grew from 8 to 30 MiB, within the limit described below. In 1287 rewinds next to
seven other writing VMs the slowest took 5 ms ([`stalls-0.4.0-0.5.0.json`](stalls-0.4.0-0.5.0.json)). Startup and idle memory are within 2% of 0.4.0 ([`compare-0.4.0-0.5.0.json`](compare-0.4.0-0.5.0.json)).

**Soak** (90 s, [`soak-0.5.0.json`](soak-0.5.0.json)): 36354 requests, 3077 groups that were kept, failed, tried or timed out, 773 rewinds, 336 branch VMs and 949 SIGKILLs after a sync, without a difference from the model.

## Version 0.4.0

New: disk block map instead of file clones, atomic `write` and `edit`. Run `make setup` or `bloodbox snapshot IMAGE` after updating: older snapshots are refused.
All comparisons ran both builds in alternation on an M5 Max with other applications in use.

**Stalls** (`python3 -I bench/stalls.py OLD NEW`, four runs, eight VMs writing files): with 0.3.1 5 of 4274 rewinds took over 200 ms, the slowest 2.6 s.
With 0.4.0 none of 5120 did, and the slowest took 4 ms.

**Latency** of 0.4.0 (`bench/marks.py`), p50 / p95 / p99 in ms:

| | alpine template 1 vCPU | ubuntu template 1 vCPU | ubuntu 4 vCPU 1 GiB, 128 MiB dirty |
|---|---|---|---|
| mark | 2.02 / 2.09 / 2.09 | 2.03 / 2.11 / 2.12 | 2.45 / 3.05 / 3.05 |
| rewind | 2.19 / 2.38 / 2.42 | 2.29 / 2.49 / 2.5 | 3.3 / 3.75 / 3.75 |
| unmark | 0.32 / 0.4 / 0.43 | 0.36 / 0.45 / 0.46 | 0.47 / 0.81 / 0.81 |
| undone attempt: mark, write, exec, rewind, unmark | 6.34 / 7.72 / 7.91 | 8.0 / 9.03 / 9.22 | 11.22 / 13.58 / 13.58 |
| snapshot | 10.06 / 10.87 / 12.21 | 13.17 / 14.16 / 14.29 | 53.5 / 66.25 / 66.25 |
| restore | 3.9 / 4.86 / 4.93 | 4.76 / 5.54 / 5.54 | 7.52 / 10.66 / 10.66 |
| new branch to first result | 7.74 / 10.27 / 10.67 | 7.78 / 11.85 / 13.37 | 9.47 / 27.66 / 27.66 |

At the median that is 8 to 13% faster than 0.3.1 for `mark` and `rewind`; the others are within 11% either way. The first write to each page after a mark still costs a copy, see 0.3.1 below.

**Repeated use** (`python3 -I bench/endurance.py 3000 OUT.json 0.3.1=OLD 0.4.0=NEW`). Each cycle writes about 2 MB to files and flushes, changes `/tmp`, goes back and verifies both:

| | 0.3.1: ms, p50 / p95 / p99 | 0.4.0 | 0.3.1: cycles/s | 0.4.0 | block file, MiB |
|---|---|---|---|---|---|
| 3000 rewinds, alpine 1 vCPU | 2.92 / 3.48 / 3.87 | 2.26 / 2.64 / 2.83 | 43.1 | 45.9 | 4.9 to 4.9 |
| 750 rewinds, ubuntu 4 vCPU 512 MiB | 3.97 / 4.53 / 5.01 | 3.02 / 3.42 / 3.68 | 34.4 | 39.0 | 4.9 to 4.9 |
| 750 restores, alpine 1 vCPU | 3.13 / 3.51 / 3.91 | 2.28 / 2.51 / 2.75 | 51.4 | 58.0 | 6.8 to 6.8 |

The footprint of the process grew equally in both builds, by at most about 33 MiB (see Limitations): over 12000 rewinds from 7.8 to 38.8 MiB halfway and 39.8 MiB at the end.

Startup, tool latency and idle memory are within 2% of 0.3.1 ([`compare-0.3.1-0.4.0.json`](compare-0.3.1-0.4.0.json)), and so is sequential disk speed in the guest, or better, with 60 samples per build.
The nine samples in [`endurance-0.3.1-0.4.0.json`](endurance-0.3.1-0.4.0.json) show 27% less for overwriting; that figure has two modes in both builds and did not repeat.

**Correctness**: `make test` runs `tests/cow_test.c`, random operations on the block map with injected write errors against a plain copy, under address and undefined behaviour sanitizers, then
29 tests on real VMs. The SDK stress and the soak passed again ([`sdk-stress-0.4.0.json`](sdk-stress-0.4.0.json), [`soak-0.4.0.json`](soak-0.4.0.json)): 28522 requests, 656 rewinds, 173 restores, 333 branch VMs and 425 SIGKILLs after a sync
without a difference from the model.

## Version 0.3.1

0.3.1 fixes a data loss bug of 0.3.0: `mark` cloned the disk just before it paused the VM, so a guest writeback in between left files that
read back as zeros after `rewind`. Do not use marks with 0.3.0. `snapshot` was not affected.

Both builds in alternation under the same load, every rollback verified (`bench/marks.py`, [`marks-0.3.0-0.3.1.json`](marks-0.3.0-0.3.1.json)), p50 in ms, 0.3.0 / **0.3.1**:

| | alpine template 1 vCPU | ubuntu template 1 vCPU | ubuntu 4 vCPU 1 GiB, 128 MiB dirty |
|---|---|---|---|
| mark | 16.04 / **2.23** | 19.55 / **2.44** | 64.63 / **2.72** |
| first 32 MiB of writes after mark | 6.11 / **18.81** | 9.31 / **23.03** | 10.17 / **20.86** |
| 32 MiB of writes, no mark | 6.12 / **5.71** | 9.42 / **8.59** | 10.34 / **9.41** |
| rewind | 3.4 / **2.56** | 4.21 / **2.88** | 8.62 / **3.68** |
| unmark | 2.09 / **0.32** | 2.62 / **0.46** | 12.82 / **0.53** |
| undone attempt: mark, write, exec, rewind, unmark | 17.09 / **7.55** | 22.01 / **9.8** | 65.15 / **12.81** |
| snapshot | 13.45 / **10.83** | 18.01 / **14.93** | 70.95 / **53.44** |
| restore | 3.31 / **3.62** | 3.99 / **4.44** | 8.29 / **8.9** |
| new branch to first result | 7.84 / **7.86** | 8.44 / **8.67** | 9.33 / **9.12** |

A mark is no longer paid for when it is taken but when memory changes: about 7 µs for each 16 KiB page first written afterwards, as the second and third
rows show. A step that overwrites more than roughly 40 MiB of guest memory costs more in total than with 0.3.0 on a small VM.
A new mark now adds nothing measurable to host memory, against 57 MiB of file cache (also written to the SSD) before; after 8 MiB of
changes it holds about 13 MiB.

Rare stalls remain (`bench/stalls.py`, [`stalls-0.3.0-0.3.1.json`](stalls-0.3.0-0.3.1.json)). With eight VMs writing files, 1 of 960 rewinds took over 200 ms (2.3 s), against 8 of 778
with 0.3.0 (worst 3.4 s). The guest's disk write is then stuck in macOS, see Limitations. Without `--checkpoints`, startup and tool latency are within 2% of 0.3.0
([`compare-0.3.0-0.3.1.json`](compare-0.3.0-0.3.1.json)).

`bench/sdk_stress.py` drives the shared Python client from eight workers for 40 s ([`sdk-stress-0.3.1.json`](sdk-stress-0.3.1.json)): 666 atomic batches and 988 attempts that
succeed, fail a check, raise or time out, 372 forks of forks, and 308 rounds in which eight VMs race for one snapshot name, restore it, branch from it and keep
their branches after it is deleted. All state matched, with no leftover files or descriptors. The soak was repeated ([`soak-0.3.1.json`](soak-0.3.1.json)): 25998 requests, 584 rewinds,
161 restores, 306 branch VMs and 362 SIGKILLs after a sync, without a difference from the model.

## Version 0.3.0

Startup, tool latency and memory without `--checkpoints` match 0.2.0 ([`compare-0.2.0-0.3.0.json`](compare-0.2.0-0.3.0.json)); so the 0.2.0 tables further down still apply.
Measured with other applications using many cores.

Checkpoints, every round verified ([`checkpoints-0.3.0.json`](checkpoints-0.3.0.json)):

| ms, p50 / p95 | alpine, template, 1 vCPU | ubuntu, template, 1 vCPU | alpine, cold, 4 vCPU, 512 MiB | alpine, template, 64 MiB dirty |
|---|---|---|---|---|
| mark | 18.1 / 20.3 | 18.7 / 22.5 | 31.8 / 34.3 | 23.7 / 24.9 |
| rewind | 4.0 / 4.2 | 4.7 / 5.1 | 4.8 / 5.4 | 5.6 / 6.1 |
| first_command_after_rewind | 0.9 / 1.1 | 2.5 / 2.8 | 1.1 / 1.3 | 0.9 / 1.1 |
| unmark | 2.5 / 3.0 | 3.0 / 3.8 | 3.7 / 4.5 | 5.5 / 6.2 |
| snapshot_durable | 15.8 / 17.1 | 20.9 / 23.1 | 26.2 / 28.6 | 34.6 / 36.2 |
| restore | 4.5 / 5.4 | 5.1 / 5.8 | 5.5 / 6.2 | 6.4 / 9.5 |
| new_branch_to_first_result | 10.8 / 11.4 | 12.8 / 14.0 | 11.7 / 12.7 | 11.3 / 12.6 |

Reading 32 small files: 0.20 ms with `read_many`, 0.90 ms one by one.

Soak (`bench/soak.py`, [`soak-0.3.0.json`](soak-0.3.0.json)): six jobs at once for 60 s with 1, 4 and 8 vCPUs. 30969 requests, 715 rewinds, 104 snapshots,
189 restores and 351 branch VMs, with every read and every rolled back workspace checked against a model on the host. Persistent disks went through
978 clean exits and 501 SIGKILLs right after a guest `sync`; no synced data was lost and `e2fsck` found both file systems clean.

Compared with a locally installed microsandbox CLI (`bench/microsandbox.py`, [`microsandbox-0.7.11.json`](microsandbox-0.7.11.json)), both with 1 vCPU, 256 MiB, uid 1000 and no
reachable network, n=20 new VMs and 60 warm loops, interleaved:

| ms, p50 / p95 | microsandbox 0.7.11 | bloodbox cold | bloodbox snapshot |
|---|---|---|---|
| run_ms | 310.3 / 375.4 | 13.7 / 15.3 | 10.4 / 12.7 |
| first_result_ms | 260.1 / 294.5 | 12.8 / 13.7 | 9.8 / 11.1 |
| warm_5_calls_ms | 112.0 / 250.8 | 2.4 / 3.4 | 2.3 / 2.8 |

The warm row compares command lines, not hypervisors: each microsandbox call starts a new `msb exec` process (6.6 ms for a no-op, five per loop),
while bloodbox keeps a pipe open. microsandbox does more per VM, for example an OCI image store, a database and a virtual network device. Its `fork` refused to
run with this network configuration and is not compared. The memory samples in the raw data were taken under heavy foreign load and are too noisy to use.

## Version 0.2.0

The M5 Max ran macOS 27.3 with other workloads active. Each VM used 256 MiB and one vCPU.

Wall clock measured by the caller, including process spawn (`/usr/bin/true` alone: 1.8 ms). Raw data: [`results-m5max.json`](results-m5max.json).
p50 / p95 in ms, n=50 new VMs; warm loop n=500 in one VM. Every output is checked.

| | run to exit | agent loop, new VM | agent loop, warm |
|---|---|---|---|
| alpine, cold | 11.1 / 11.8 | 12.1 / 12.7 | 0.99 / 1.26 |
| alpine, snapshot | 8.3 / 9.1 | 9.1 / 9.8 | 0.99 / 1.28 |
| ubuntu, cold | 11.3 / 12.1 | 16.0 / 16.7 | 1.68 / 1.99 |
| ubuntu, snapshot | 8.4 / 9.2 | 11.2 / 12.3 | 1.85 / 2.48 |

The agent loop is `bench/workload.py`: create, read, test, patch and retest a script, five `/bin/sh -c` calls.

Tool latency through JSON and a pipe, n=500 (1 MiB: n=50), snapshot-started VM, p50 / p99 in ms:

| | alpine | ubuntu |
|---|---|---|
| ping | 0.021 / 0.027 | 0.021 / 0.028 |
| exec_printf_builtin | 0.113 / 0.255 | 0.132 / 0.200 |
| exec_cat_external | 0.160 / 0.500 | 0.530 / 0.809 |
| exec_argv_cat | 0.097 / 0.432 | 0.440 / 0.678 |
| exec_argv_stdin_1KiB | 0.107 / 0.447 | 0.443 / 0.702 |
| exec_pipeline | 0.436 / 0.707 | 1.550 / 2.304 |
| read_1KiB | 0.027 / 0.075 | 0.027 / 0.067 |
| write_1KiB | 0.061 / 0.101 | 0.062 / 0.164 |
| edit_1KiB | 0.034 / 0.047 | 0.036 / 0.081 |
| read_1MiB | 2.178 / 2.436 | 2.286 / 2.663 |
| write_1MiB | 1.949 / 2.314 | 2.148 / 5.178 |

Memory per Alpine VM, change in system-wide anonymous + wired + compressed memory:

| | VMs x trials | median MiB | range |
|---|---|---|---|
| idle, cold | 100 x 5 | 16.7 | 13.9 to 17.8 |
| idle, snapshot | 100 x 5 | 7.8 | 5.5 to 10.5 |
| guest page cache just filled | 24 x 3 | 257.7 | 254.2 to 269.5 |
| filled, then 6 s idle, cold | 24 x 3 | 39.4 | 35.6 to 60.2 |
| filled, then 6 s idle, snapshot | 24 x 3 | 26.7 | 10.1 to 56.0 |

100 VMs started at once had all answered after 193 ms cold, 181 ms from snapshot.

Against 0.1.0, both builds run alternately under the same load ([`compare-0.1.0-0.2.0.json`](compare-0.1.0-0.2.0.json), p50):

| | 0.1.0 | 0.2.0 | change |
|---|---|---|---|
| alpine_cold_run_ms | 13.77 | 11.51 | -16% |
| alpine_snapshot_run_ms | 10.29 | 8.80 | -14% |
| alpine_warm_5_calls_ms | 1.07 | 1.03 | -4% |
| ubuntu_cold_run_ms | 15.16 | 11.87 | -22% |
| ubuntu_snapshot_run_ms | 9.33 | 8.98 | -4% |
| ubuntu_warm_5_calls_ms | 1.97 | 1.86 | -6% |
| system_mib_per_vm_cold | 21.55 | 17.33 | -20% |
| system_mib_per_vm_snapshot | 8.40 | 7.92 | -6% |
| system_mib_per_vm_filled_then_6s_idle | 260.57 | 25.58 | -90% |

"Cold" is a full kernel boot in a new VM with a warm host file cache; a first run after a host reboot was not measured.
This run was started only once the spawn time of `/usr/bin/true` was back to normal. An earlier run, disturbed by other
applications using many cores, is kept as [`results-m5max-loaded.json`](results-m5max-loaded.json); its times are up to several times higher.
Numbers from separate runs differ by 20% or more with the load on this Mac, so compare builds only with `bench/compare.py`.
`footprint_bytes` / `host_footprint_bytes` is macOS `phys_footprint`. It counts pages touched by both guest
and VMM twice, so it can read almost double the real figure: treat it as an upper bound.
Disk figures in the raw data go through the host file cache and are not SSD speeds.
