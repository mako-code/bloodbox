# Local comparison on 2026-12-31

One Linux 7.3.0-23-generic host with an AMD EPYC 7763 64-Core Processor and 32 available CPUs. The [run manifest](matrix.json) records the artifact hashes, order and load. Each runtime and image has 20 fresh launches, 20 five-command loops and 200 samples per warm operation over 4 blocks.

Times are in milliseconds. Idle PSS and allocated checkpoint storage are in MiB. Lower values are better. A dash means no comparable sample. Launch and restore end at the first checked shell output. Cold here means a new sandbox with the image already available locally. See the [method and differences between runtimes](../README.md) before comparing rows.

The first tables separate VMs from process and userspace-kernel sandboxes. Each coding loop creates a script, reads it, checks a failing test, fixes the script and tests again. All five steps use separate shells. Every output is checked.

## Alpine

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 29.467 | 0.590 | 0.887 | 5.553 | 0.061 | 16.35 |
| Cloud Hypervisor | 182.518 | 0.707 | 0.961 | 5.216 | 0.204 | 34.43 |
| QEMU | 242.803 | 0.914 | 1.163 | 6.590 | 0.485 | 61.58 |
| Firecracker | 435.695 | 0.856 | 1.133 | 6.620 | 0.294 | 21.90 |
| libkrun | 446.463 | 1.161 | 1.464 | 7.921 | 0.545 | 20.85 |
| BoxLite | 1447.281 | 5.198 | 5.779 | 30.251 | — | 102.72 |
| microsandbox | 2115.750 | 10.888 | 11.546 | 87.440 | 6.229 | 70.02 |
| SmolVM | 2183.089 | 1.460 | 2.251 | 12.118 | — | 108.30 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 42.943 | 0.763 | 1.228 | 7.332 | 0.109 | 16.45 |
| Cloud Hypervisor | 208.323 | 0.949 | 1.182 | 6.281 | 0.348 | 34.43 |
| QEMU | 278.497 | 2.008 | 2.384 | 9.671 | 1.260 | 62.41 |
| Firecracker | 510.580 | 1.122 | 1.520 | 7.961 | 0.557 | 21.90 |
| libkrun | 520.271 | 1.700 | 1.860 | 8.988 | 0.782 | 20.86 |
| BoxLite | 1705.984 | 7.354 | 7.191 | 35.675 | — | 102.99 |
| microsandbox | 2372.848 | 24.700 | 24.469 | 120.364 | 9.027 | 70.32 |
| SmolVM | 2335.800 | 2.535 | 3.721 | 14.545 | — | 108.57 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 14.993 | 1.156 | 2.148 | 14.343 |
| crun | 16.323 | 1.040 | 1.751 | 11.378 |
| runc | 62.993 | 1.308 | 2.201 | 13.385 |
| gVisor | 88.601 | 7.047 | 13.694 | 88.775 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 26.201 | 1.857 | 3.060 | 17.365 |
| crun | 18.747 | 1.683 | 2.663 | 16.177 |
| runc | 93.335 | 1.810 | 2.973 | 15.765 |
| gVisor | 108.851 | 10.580 | 19.154 | 110.635 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 39.698 | 39.698 | 31.857 | 27.96 |
| Cloud Hypervisor | 17.589 | 89.264 | 72.352 | 64.04 |
| QEMU | 212.948 | 260.286 | 103.516 | 26.03 |
| Firecracker | 83.487 | 84.212 | 50.467 | 64.02 |
| microsandbox | 540.820 | — | 487.191 | — |
| SmolVM | 1246.884 | — | 568.901 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 80.832 | 80.832 | 46.035 | 27.96 |
| Cloud Hypervisor | 49.523 | 106.334 | 86.659 | 64.04 |
| QEMU | 227.632 | 290.724 | 147.388 | 26.07 |
| Firecracker | 283.048 | 283.640 | 69.124 | 64.02 |
| microsandbox | 678.485 | — | 576.529 | — |
| SmolVM | 1352.734 | — | 636.239 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 69.229 | 1400.409 | — | — |
| SmolVM | — | — | 44.099 | 40.603 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 6.19× | 4/4 |
| Shell | Cloud Hypervisor | 1.20× | 4/4 |
| Write + cat | Cloud Hypervisor | 1.08× | 4/4 |
| Coding loop | Cloud Hypervisor | 0.94× | 0/4 |
| Read | Cloud Hypervisor | 3.36× | 4/4 |
| Idle PSS | libkrun | 1.28× | 4/4 |
| Save | Cloud Hypervisor | 0.44× | 0/4 |
| Synced | Firecracker | 2.12× | 4/4 |
| Restore | Firecracker | 1.58× | 4/4 |
| Stored | QEMU | 0.93× | 0/4 |

## Ubuntu

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 28.806 | 0.810 | 1.368 | 7.919 | 0.063 | 17.38 |
| Cloud Hypervisor | 197.331 | 0.907 | 1.478 | 9.166 | 0.286 | 34.44 |
| QEMU | 266.285 | 1.081 | 1.679 | 9.183 | 0.434 | 61.57 |
| Firecracker | 446.495 | 1.043 | 1.672 | 8.745 | 0.306 | 22.12 |
| libkrun | 486.444 | 1.374 | 1.918 | 10.370 | 0.532 | 21.22 |
| BoxLite | 1467.599 | 6.337 | 7.836 | 40.837 | — | 103.95 |
| microsandbox | 2035.626 | 19.916 | 23.980 | 113.061 | 6.730 | 70.33 |
| SmolVM | 2312.098 | 2.205 | 4.127 | 21.148 | — | 109.02 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 41.803 | 1.026 | 1.793 | 10.170 | 0.103 | 17.40 |
| Cloud Hypervisor | 263.936 | 1.718 | 2.773 | 13.327 | 1.159 | 34.44 |
| QEMU | 291.150 | 1.430 | 2.094 | 11.328 | 0.740 | 61.62 |
| Firecracker | 573.942 | 1.356 | 2.048 | 9.387 | 0.561 | 22.13 |
| libkrun | 632.025 | 1.699 | 2.423 | 12.727 | 0.757 | 21.23 |
| BoxLite | 1683.031 | 9.193 | 9.049 | 46.940 | — | 104.27 |
| microsandbox | 2454.642 | 25.013 | 27.810 | 127.175 | 8.669 | 70.48 |
| SmolVM | 2760.416 | 2.880 | 5.067 | 32.376 | — | 110.09 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 15.411 | 1.437 | 3.191 | 19.224 |
| crun | 17.667 | 1.229 | 2.756 | 16.382 |
| runc | 62.048 | 1.448 | 3.158 | 17.373 |
| gVisor | 98.977 | 9.127 | 19.393 | 110.127 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 20.368 | 2.525 | 4.523 | 22.366 |
| crun | 21.149 | 1.796 | 4.221 | 20.169 |
| runc | 68.882 | 2.320 | 4.280 | 22.853 |
| gVisor | 140.364 | 13.553 | 29.226 | 167.675 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 41.160 | 41.160 | 34.486 | 27.96 |
| Cloud Hypervisor | 20.258 | 87.142 | 76.756 | 64.04 |
| QEMU | 213.476 | 264.501 | 102.059 | 26.31 |
| Firecracker | 92.505 | 93.332 | 65.220 | 64.02 |
| microsandbox | 545.558 | — | 486.701 | — |
| SmolVM | 1585.382 | — | 878.770 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 80.931 | 80.931 | 47.963 | 27.96 |
| Cloud Hypervisor | 138.178 | 213.404 | 102.838 | 64.04 |
| QEMU | 229.305 | 285.778 | 185.745 | 26.32 |
| Firecracker | 140.752 | 141.404 | 73.064 | 64.02 |
| microsandbox | 787.335 | — | 738.214 | — |
| SmolVM | 2021.948 | — | 993.259 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 71.731 | 1428.217 | — | — |
| SmolVM | — | — | 44.589 | 41.680 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 6.85× | 4/4 |
| Shell | Cloud Hypervisor | 1.12× | 3/4 |
| Write + cat | Cloud Hypervisor | 1.08× | 2/4 |
| Coding loop | Firecracker | 1.10× | 3/4 |
| Read | Cloud Hypervisor | 4.55× | 4/4 |
| Idle PSS | libkrun | 1.22× | 4/4 |
| Save | Cloud Hypervisor | 0.49× | 1/4 |
| Synced | Cloud Hypervisor | 2.12× | 4/4 |
| Restore | Firecracker | 1.89× | 4/4 |
| Stored | QEMU | 0.94× | 0/4 |

## Runtime builds and samples

| Runtime | Alpine | Ubuntu |
| --- | --- | --- |
| Bloodbox | [0.1.9](bloodbox-alpine.json) | [0.1.9](bloodbox-ubuntu.json) |
| microsandbox | [0.8.7](microsandbox-alpine.json) | [0.8.7](microsandbox-ubuntu.json) |
| Firecracker | [1.19.0](firecracker-alpine.json) | [1.19.0](firecracker-ubuntu.json) |
| QEMU | [10.2.1](qemu-alpine.json) | [10.2.1](qemu-ubuntu.json) |
| Cloud Hypervisor | [55.0](cloud-hypervisor-alpine.json) | [55.0](cloud-hypervisor-ubuntu.json) |
| libkrun | [2.0.0](libkrun-alpine.json) | [2.0.0](libkrun-ubuntu.json) |
| BoxLite | [0.19.0](boxlite-alpine.json) | [0.19.0](boxlite-ubuntu.json) |
| SmolVM | [1.47.1](smolvm-alpine.json) | [1.47.1](smolvm-ubuntu.json) |
| Bubblewrap | [0.11.1](bubblewrap-alpine.json) | [0.11.1](bubblewrap-ubuntu.json) |
| crun | [1.21](crun-alpine.json) | [1.21](crun-ubuntu.json) |
| runc | [1.4.0-0ubuntu1](runc-alpine.json) | [1.4.0-0ubuntu1](runc-ubuntu.json) |
| gVisor | [release-20261229.0](gvisor-alpine.json) | [release-20261229.0](gvisor-ubuntu.json) |
