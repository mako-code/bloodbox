# Local comparison on 2026-12-29

One Linux 7.3.0-23-generic host with an AMD EPYC 7763 64-Core Processor and 32 available CPUs. The [run manifest](matrix.json) records the artifact hashes, order and load. Each runtime and image has 20 fresh launches, 20 five-command loops and 200 samples per warm operation over 4 blocks.

Times are in milliseconds. Idle PSS and allocated checkpoint storage are in MiB. Lower values are better. A dash means no comparable sample. Launch and restore end at the first checked shell output. Cold here means a new sandbox with the image already available locally. See the [method and differences between runtimes](../README.md) before comparing rows.

The first tables separate VMs from process and userspace-kernel sandboxes. Each coding loop creates a script, reads it, checks a failing test, fixes the script and tests again. All five steps use separate shells. Every output is checked.

This older manifest predates output digests. Sample counts and order were checked.

## Alpine

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 74.523 | 0.604 | 0.964 | 5.441 | 0.061 | 15.27 |
| Cloud Hypervisor | 152.889 | 0.654 | 0.915 | 5.213 | 0.199 | 34.05 |
| QEMU | 181.012 | 0.836 | 1.080 | 6.071 | 0.406 | 65.51 |
| libkrun | 382.124 | 1.223 | 1.607 | 8.211 | 0.558 | 20.88 |
| Firecracker | 419.695 | 0.876 | 1.110 | 6.759 | 0.299 | 21.94 |
| BoxLite | 1231.520 | 4.565 | 4.809 | 26.618 | — | 102.09 |
| microsandbox | 2084.277 | 10.427 | 21.173 | 87.353 | 6.999 | 69.97 |
| SmolVM | 2117.235 | 1.354 | 2.110 | 11.586 | — | 108.18 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 84.289 | 1.165 | 1.508 | 9.209 | 0.111 | 15.29 |
| Cloud Hypervisor | 177.004 | 0.893 | 1.060 | 6.116 | 0.331 | 34.05 |
| QEMU | 200.581 | 1.186 | 1.281 | 6.835 | 0.579 | 65.65 |
| libkrun | 450.524 | 2.414 | 2.696 | 15.968 | 1.682 | 20.88 |
| Firecracker | 467.926 | 1.264 | 1.331 | 7.443 | 0.499 | 21.95 |
| BoxLite | 1425.584 | 6.242 | 7.088 | 31.964 | — | 102.39 |
| microsandbox | 2422.505 | 25.988 | 26.386 | 126.671 | 9.733 | 70.34 |
| SmolVM | 2372.227 | 2.503 | 3.118 | 14.096 | — | 108.58 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 14.598 | 1.102 | 1.880 | 11.683 |
| crun | 16.767 | 0.895 | 1.696 | 12.877 |
| runc | 59.422 | 1.128 | 1.909 | 13.653 |
| gVisor | 83.937 | 6.764 | 12.472 | 91.342 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 17.129 | 1.758 | 2.656 | 14.363 |
| crun | 23.094 | 1.711 | 2.661 | 14.826 |
| runc | 77.009 | 1.825 | 2.751 | 16.246 |
| gVisor | 111.737 | 10.421 | 17.977 | 102.395 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 43.219 | 43.219 | 32.260 | 20.80 |
| Cloud Hypervisor | 15.496 | 90.279 | 56.271 | 64.04 |
| QEMU | 210.937 | 267.049 | 81.586 | 26.07 |
| Firecracker | 93.392 | 93.950 | 48.549 | 64.02 |
| microsandbox | 632.839 | — | 488.983 | — |
| SmolVM | 1227.680 | — | 570.488 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 118.227 | 118.227 | 34.694 | 20.86 |
| Cloud Hypervisor | 17.846 | 116.600 | 65.261 | 64.04 |
| QEMU | 215.476 | 281.795 | 90.989 | 26.07 |
| Firecracker | 211.719 | 217.288 | 61.525 | 64.02 |
| microsandbox | 825.736 | — | 592.661 | — |
| SmolVM | 1505.686 | — | 716.050 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 74.783 | 1247.926 | — | — |
| SmolVM | — | — | 42.922 | 39.066 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 2.05× | 4/4 |
| Shell | Cloud Hypervisor | 1.08× | 2/4 |
| Write + cat | Cloud Hypervisor | 0.95× | 2/4 |
| Coding loop | Cloud Hypervisor | 0.96× | 2/4 |
| Read | Cloud Hypervisor | 3.27× | 4/4 |
| Idle PSS | libkrun | 1.37× | 4/4 |
| Save | Cloud Hypervisor | 0.36× | 0/4 |
| Synced | Cloud Hypervisor | 2.09× | 4/4 |
| Restore | Firecracker | 1.50× | 4/4 |
| Stored | QEMU | 1.25× | 4/4 |

## Ubuntu

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 81.644 | 1.370 | 2.460 | 14.182 | 0.054 | 16.21 |
| Cloud Hypervisor | 167.946 | 1.339 | 2.344 | 12.325 | 0.214 | 34.05 |
| QEMU | 208.841 | 1.697 | 2.905 | 14.816 | 0.388 | 65.54 |
| libkrun | 389.810 | 1.841 | 3.067 | 15.191 | 0.470 | 21.24 |
| Firecracker | 453.683 | 1.822 | 2.956 | 16.183 | 0.332 | 22.16 |
| BoxLite | 1273.255 | 5.705 | 7.720 | 35.462 | — | 103.38 |
| microsandbox | 2033.119 | 11.469 | 23.700 | 105.445 | 6.719 | 70.16 |
| SmolVM | 2143.804 | 2.349 | 3.950 | 21.617 | — | 108.85 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 94.762 | 1.860 | 3.304 | 15.815 | 0.098 | 16.23 |
| Cloud Hypervisor | 198.235 | 1.721 | 3.057 | 15.711 | 0.324 | 34.06 |
| QEMU | 252.555 | 2.026 | 3.366 | 15.973 | 0.491 | 65.60 |
| libkrun | 412.621 | 2.280 | 3.661 | 17.724 | 0.685 | 21.25 |
| Firecracker | 530.262 | 2.876 | 4.041 | 18.769 | 1.350 | 22.17 |
| BoxLite | 1373.976 | 7.643 | 9.471 | 39.242 | — | 103.60 |
| microsandbox | 2867.835 | 24.386 | 27.495 | 117.501 | 8.516 | 70.59 |
| SmolVM | 2640.091 | 3.367 | 4.736 | 24.427 | — | 110.14 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 14.148 | 1.357 | 2.766 | 17.036 |
| crun | 17.046 | 1.103 | 2.521 | 14.438 |
| runc | 60.600 | 1.835 | 3.382 | 16.541 |
| gVisor | 92.281 | 8.239 | 19.067 | 116.290 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 16.289 | 1.957 | 4.042 | 19.703 |
| crun | 23.570 | 1.803 | 3.684 | 17.712 |
| runc | 81.104 | 3.755 | 5.022 | 21.674 |
| gVisor | 124.323 | 12.271 | 25.458 | 138.073 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 53.520 | 53.520 | 36.147 | 21.29 |
| Cloud Hypervisor | 15.853 | 91.737 | 62.155 | 64.04 |
| QEMU | 210.842 | 269.542 | 86.554 | 26.34 |
| Firecracker | 127.295 | 128.854 | 58.854 | 64.02 |
| microsandbox | 619.301 | — | 483.028 | — |
| SmolVM | 1565.047 | — | 896.051 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 96.916 | 96.916 | 42.570 | 22.64 |
| Cloud Hypervisor | 26.354 | 123.185 | 78.387 | 64.04 |
| QEMU | 219.781 | 292.770 | 99.310 | 26.34 |
| Firecracker | 247.251 | 250.890 | 71.958 | 64.02 |
| microsandbox | 814.984 | — | 623.730 | — |
| SmolVM | 1849.334 | — | 1060.831 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 72.823 | 1226.411 | — | — |
| SmolVM | — | — | 44.980 | 40.608 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 2.06× | 4/4 |
| Shell | Cloud Hypervisor | 0.98× | 2/4 |
| Write + cat | Cloud Hypervisor | 0.95× | 1/4 |
| Coding loop | Cloud Hypervisor | 0.87× | 0/4 |
| Read | Cloud Hypervisor | 3.93× | 4/4 |
| Idle PSS | libkrun | 1.31× | 4/4 |
| Save | Cloud Hypervisor | 0.30× | 0/4 |
| Synced | Cloud Hypervisor | 1.71× | 4/4 |
| Restore | Firecracker | 1.63× | 4/4 |
| Stored | QEMU | 1.24× | 4/4 |

## Runtime builds and samples

| Runtime | Alpine | Ubuntu |
| --- | --- | --- |
| Bloodbox | [0.3.0](bloodbox-alpine.json) | [0.3.0](bloodbox-ubuntu.json) |
| microsandbox | [0.8.7](microsandbox-alpine.json) | [0.8.7](microsandbox-ubuntu.json) |
| Firecracker | [1.19.0](firecracker-alpine.json) | [1.19.0](firecracker-ubuntu.json) |
| QEMU | [10.2.1](qemu-alpine.json) | [10.2.1](qemu-ubuntu.json) |
| Cloud Hypervisor | [55.0](cloud-hypervisor-alpine.json) | [55.0](cloud-hypervisor-ubuntu.json) |
| libkrun | [2.0.0](libkrun-alpine.json) | [2.0.0](libkrun-ubuntu.json) |
| BoxLite | [0.18.0](boxlite-alpine.json) | [0.18.0](boxlite-ubuntu.json) |
| SmolVM | [1.46.2](smolvm-alpine.json) | [1.46.2](smolvm-ubuntu.json) |
| Bubblewrap | [0.11.1](bubblewrap-alpine.json) | [0.11.1](bubblewrap-ubuntu.json) |
| crun | [1.21](crun-alpine.json) | [1.21](crun-ubuntu.json) |
| runc | [1.4.0-0ubuntu1](runc-alpine.json) | [1.4.0-0ubuntu1](runc-ubuntu.json) |
| gVisor | [release-20261229.0](gvisor-alpine.json) | [release-20261229.0](gvisor-ubuntu.json) |
