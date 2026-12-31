# Local comparison on 2026-12-31

One Linux 7.3.0-23-generic host with an AMD EPYC 7763 64-Core Processor and 32 available CPUs. The [run manifest](matrix.json) records the artifact hashes, order and load. Each runtime and image has 20 fresh launches, 20 five-command loops and 200 samples per warm operation over 4 blocks.

Times are in milliseconds. Idle PSS and allocated checkpoint storage are in MiB. Lower values are better. A dash means no comparable sample. Launch and restore end at the first checked shell output. Cold here means a new sandbox with the image already available locally. See the [method and differences between runtimes](../README.md) before comparing rows.

The first tables separate VMs from process and userspace-kernel sandboxes. Each coding loop creates a script, reads it, checks a failing test, fixes the script and tests again. All five steps use separate shells. Every output is checked.

## Alpine

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 24.551 | 0.552 | 0.826 | 4.850 | 0.065 | 16.49 |
| Cloud Hypervisor | 168.564 | 0.687 | 0.949 | 5.097 | 0.204 | 34.43 |
| QEMU | 205.004 | 0.786 | 1.010 | 5.769 | 0.376 | 62.35 |
| libkrun | 369.982 | 1.147 | 1.383 | 7.416 | 0.473 | 20.85 |
| Firecracker | 394.137 | 0.897 | 1.190 | 6.697 | 0.311 | 21.90 |
| BoxLite | 1211.228 | 4.621 | 4.945 | 27.362 | — | 102.72 |
| microsandbox | 1853.073 | 8.596 | 10.150 | 41.417 | 5.194 | 70.00 |
| SmolVM | 2005.413 | 1.409 | 2.177 | 11.890 | — | 108.41 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 37.372 | 0.741 | 1.014 | 5.178 | 0.111 | 16.99 |
| Cloud Hypervisor | 192.662 | 0.916 | 1.125 | 5.865 | 0.313 | 34.43 |
| QEMU | 215.406 | 0.954 | 1.177 | 7.573 | 0.511 | 62.44 |
| libkrun | 398.570 | 1.461 | 1.665 | 8.577 | 0.637 | 20.86 |
| Firecracker | 429.390 | 1.296 | 1.546 | 7.990 | 0.539 | 21.90 |
| BoxLite | 1330.668 | 7.144 | 6.541 | 30.777 | — | 102.93 |
| microsandbox | 1997.017 | 16.671 | 21.814 | 70.376 | 6.438 | 70.26 |
| SmolVM | 2105.368 | 2.855 | 2.963 | 13.186 | — | 109.58 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 13.090 | 1.027 | 1.799 | 11.918 |
| crun | 15.632 | 0.945 | 1.718 | 11.665 |
| runc | 58.689 | 1.202 | 1.881 | 12.909 |
| gVisor | 82.343 | 6.608 | 11.874 | 76.146 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 15.405 | 1.425 | 2.393 | 14.089 |
| crun | 20.235 | 1.759 | 2.996 | 16.122 |
| runc | 91.569 | 1.961 | 3.486 | 18.622 |
| gVisor | 88.134 | 9.494 | 15.957 | 84.449 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 41.840 | 41.840 | 30.028 | 22.65 |
| Cloud Hypervisor | 16.479 | 83.778 | 61.311 | 64.04 |
| QEMU | 211.254 | 255.687 | 88.336 | 26.03 |
| Firecracker | 81.404 | 81.965 | 44.791 | 64.02 |
| microsandbox | 471.064 | — | 433.797 | — |
| SmolVM | 1116.901 | — | 518.022 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 73.400 | 73.400 | 40.761 | 22.65 |
| Cloud Hypervisor | 33.204 | 113.958 | 67.842 | 64.04 |
| QEMU | 213.186 | 299.327 | 96.143 | 26.04 |
| Firecracker | 96.312 | 96.854 | 48.748 | 64.02 |
| microsandbox | 535.409 | — | 470.558 | — |
| SmolVM | 1296.336 | — | 554.421 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 66.569 | 1192.959 | — | — |
| SmolVM | — | — | 41.393 | 38.285 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 6.87× | 4/4 |
| Shell | Cloud Hypervisor | 1.24× | 4/4 |
| Write + cat | Cloud Hypervisor | 1.15× | 4/4 |
| Coding loop | Cloud Hypervisor | 1.05× | 4/4 |
| Read | Cloud Hypervisor | 3.15× | 4/4 |
| Idle PSS | libkrun | 1.26× | 4/4 |
| Save | Cloud Hypervisor | 0.39× | 0/4 |
| Synced | Firecracker | 1.96× | 4/4 |
| Restore | Firecracker | 1.49× | 4/4 |
| Stored | QEMU | 1.15× | 4/4 |

## Ubuntu

### Virtual machines

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 25.730 | 0.762 | 1.277 | 7.358 | 0.062 | 19.30 |
| Cloud Hypervisor | 174.302 | 0.803 | 1.366 | 7.874 | 0.220 | 34.44 |
| QEMU | 227.494 | 1.010 | 1.578 | 8.334 | 0.409 | 62.37 |
| libkrun | 396.378 | 1.285 | 1.684 | 9.576 | 0.438 | 21.23 |
| Firecracker | 410.629 | 0.956 | 1.531 | 9.093 | 0.308 | 22.12 |
| BoxLite | 1211.339 | 5.566 | 7.461 | 38.080 | — | 103.88 |
| microsandbox | 1887.910 | 9.192 | 21.259 | 102.446 | 5.800 | 70.30 |
| SmolVM | 2082.849 | 2.139 | 4.129 | 19.822 | — | 108.98 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop | Read | Idle PSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Bloodbox | 39.382 | 0.894 | 1.528 | 8.764 | 0.111 | 19.37 |
| Cloud Hypervisor | 208.031 | 0.955 | 1.602 | 8.399 | 0.402 | 34.44 |
| QEMU | 238.605 | 1.251 | 1.861 | 9.522 | 0.558 | 62.44 |
| libkrun | 412.834 | 1.537 | 2.046 | 11.165 | 0.594 | 21.24 |
| Firecracker | 469.401 | 1.226 | 1.849 | 10.276 | 0.500 | 22.13 |
| BoxLite | 1350.651 | 6.992 | 9.066 | 41.996 | — | 104.00 |
| microsandbox | 2123.482 | 24.085 | 24.651 | 122.152 | 7.442 | 70.49 |
| SmolVM | 2240.575 | 3.017 | 4.983 | 21.688 | — | 109.26 |

### Other isolation models

Medians

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 13.530 | 1.377 | 2.709 | 15.377 |
| crun | 15.868 | 1.188 | 2.364 | 14.273 |
| runc | 59.359 | 1.322 | 2.577 | 14.909 |
| gVisor | 87.399 | 7.838 | 17.231 | 105.471 |

95th percentiles by nearest rank

| Runtime | Launch | Shell | Write + cat | Coding loop |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 15.536 | 2.073 | 3.620 | 18.422 |
| crun | 20.360 | 2.097 | 4.283 | 19.588 |
| runc | 73.734 | 2.617 | 4.818 | 24.178 |
| gVisor | 136.594 | 12.015 | 22.396 | 118.252 |

### Live checkpoints

Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes where measured. Bloodbox’s default save already includes those flushes. Restore is checked for live state continuity.

Medians

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 43.075 | 43.075 | 30.814 | 27.96 |
| Cloud Hypervisor | 16.220 | 79.903 | 63.287 | 64.04 |
| QEMU | 211.372 | 260.537 | 93.712 | 26.31 |
| Firecracker | 80.280 | 80.901 | 54.298 | 64.02 |
| microsandbox | 497.185 | — | 454.813 | — |
| SmolVM | 1444.851 | — | 826.469 | — |

95th percentiles by nearest rank

| Runtime | Save | Synced | Restore | Stored |
| --- | ---: | ---: | ---: | ---: |
| Bloodbox | 67.304 | 67.304 | 44.859 | 27.96 |
| Cloud Hypervisor | 67.053 | 137.322 | 71.396 | 64.04 |
| QEMU | 213.507 | 267.910 | 100.914 | 26.32 |
| Firecracker | 96.160 | 96.872 | 61.585 | 64.02 |
| microsandbox | 585.053 | — | 521.669 | — |
| SmolVM | 1681.068 | — | 938.799 | — |

### Separate operations

Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. The primary SmolVM shell samples use an established stream.

| Runtime | Disk save | Disk restore | CLI shell | Stream setup |
| --- | ---: | ---: | ---: | ---: |
| BoxLite | 67.143 | 1221.324 | — | — |
| SmolVM | — | — | 41.097 | 43.311 |

### Block comparisons

A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median among the other measured VMs with that operation. The final column compares the two medians within each rotating block. Ties count for neither runtime. These counts describe variability on this host and do not establish statistical significance.

| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | ---: | ---: |
| Launch | Cloud Hypervisor | 6.77× | 4/4 |
| Shell | Cloud Hypervisor | 1.05× | 4/4 |
| Write + cat | Cloud Hypervisor | 1.07× | 3/4 |
| Coding loop | Cloud Hypervisor | 1.07× | 2/4 |
| Read | Cloud Hypervisor | 3.56× | 4/4 |
| Idle PSS | libkrun | 1.10× | 4/4 |
| Save | Cloud Hypervisor | 0.38× | 0/4 |
| Synced | Cloud Hypervisor | 1.85× | 4/4 |
| Restore | Firecracker | 1.76× | 4/4 |
| Stored | QEMU | 0.94× | 0/4 |

## Runtime builds and samples

| Runtime | Alpine | Ubuntu |
| --- | --- | --- |
| Bloodbox | [0.1.10](bloodbox-alpine.json) | [0.1.10](bloodbox-ubuntu.json) |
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
