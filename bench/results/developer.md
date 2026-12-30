# Developer tasks on 2026-12-29

Linux 7.3.0-23-generic, AMD EPYC 7763 64-Core Processor, 32 available CPUs. Each VM requests one vCPU and 256 MiB. Each configuration has 12 fresh launches and 60 checked warm repair loops in 4 blocks. [Raw observations](developer.json) include image preparation and input hashes. [Method and runtime differences](../README.md#developer-workloads) apply to all tables.

Each entry is the **median / p95** by nearest rank. Times are milliseconds. PSS is in MiB after the last repair loop. Smaller values are better. The first task starts a new sandbox and runs the original program through checked output. A warm task measures the same first step in an existing session. Edit and test includes that step plus source verification, the fix and two passing tests. Teardown is measured separately. Initial image preparation is excluded.

Each ratio compares a fixed Bloodbox profile to the lowest median among other VMs for that measure. Above 1 favors Bloodbox. The block column counts strict wins across the alternating orders. These descriptive values do not measure statistical significance.

## Python

Every measured session reported executable SHA-256 `c5d7edc40ae7e9b8142b97856c6ea56f8ab7f97677cf9f90d68dda0dba266f68`.

### Virtual machines

| Runtime | First task | Warm task | Edit and test | PSS | Teardown |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bloodbox DAX | 143.373 / 210.514 | 42.319 / 53.100 | 128.678 / 163.599 | 28.35 / 28.38 | 20.366 / 55.341 |
| Bloodbox | 168.890 / 460.665 | 37.526 / 48.084 | 112.241 / 144.445 | 27.55 / 27.95 | 21.011 / 25.588 |
| Cloud Hypervisor | 257.942 / 306.441 | 37.851 / 57.074 | 114.656 / 171.169 | 42.06 / 42.07 | 17.342 / 32.504 |
| QEMU | 401.463 / 1320.971 | 40.747 / 50.381 | 124.451 / 147.627 | 73.45 / 73.67 | 24.205 / 47.036 |
| Firecracker | 783.283 / 959.159 | 38.549 / 48.616 | 120.655 / 154.257 | 31.60 / 31.62 | 25.472 / 48.668 |
| libkrun | 788.836 / 942.836 | 41.125 / 51.984 | 128.322 / 145.246 | 30.68 / 30.70 | 25.758 / 35.034 |
| BoxLite | 1678.072 / 2067.339 | 51.184 / 78.284 | 161.881 / 234.883 | 114.74 / 115.00 | 54.229 / 58.941 |
| SmolVM | 2600.579 / 2985.928 | 43.055 / 53.363 | 134.915 / 153.166 | 116.51 / 118.33 | 412.305 / 492.597 |
| microsandbox | 3005.923 / 3556.445 | 67.358 / 87.365 | 243.290 / 316.831 | 82.82 / 83.19 | 141.942 / 202.437 |

### Other isolation models

| Runtime | First task | Warm task | Edit and test | Teardown |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 64.671 / 79.788 | 49.298 / 59.313 | 152.676 / 172.955 | 1.398 / 8.235 |
| crun | 69.591 / 80.036 | 48.707 / 58.067 | 152.952 / 176.281 | 3.597 / 8.113 |
| runc | 108.463 / 135.768 | 48.524 / 66.197 | 153.465 / 202.223 | 7.885 / 32.198 |
| gVisor | 247.115 / 329.806 | 155.394 / 210.936 | 506.875 / 689.813 | 16.011 / 32.860 |

### Block comparisons

| Bloodbox profile | Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | --- | ---: | ---: |
| Bloodbox | First task | Cloud Hypervisor | 1.53× | 4/4 |
| Bloodbox DAX | First task | Cloud Hypervisor | 1.80× | 4/4 |
| Bloodbox | Warm task | Cloud Hypervisor | 1.01× | 2/4 |
| Bloodbox DAX | Warm task | Cloud Hypervisor | 0.89× | 1/4 |
| Bloodbox | Edit and test | Cloud Hypervisor | 1.02× | 2/4 |
| Bloodbox DAX | Edit and test | Cloud Hypervisor | 0.89× | 1/4 |
| Bloodbox | PSS | libkrun | 1.11× | 4/4 |
| Bloodbox DAX | PSS | libkrun | 1.08× | 4/4 |
| Bloodbox | Teardown | Cloud Hypervisor | 0.83× | 1/4 |
| Bloodbox DAX | Teardown | Cloud Hypervisor | 0.85× | 1/4 |

### Runtime details

Preparation is the median first-task time of the extra unmeasured launch in each block. It can include layer setup inside the runtime. Archive construction and image imports performed ahead of this launch are outside this interval.

| Runtime | Version | Kernel reported in sandbox | UID | Preparation (ms) |
| --- | --- | --- | ---: | ---: |
| Bloodbox | 0.3.0 | 6.18.71 | 1000 | 164.876 |
| Bloodbox DAX | 0.3.0 | 6.18.71 | 1000 | 178.019 |
| microsandbox | 0.8.7 | 6.12.118 | 0 | 2892.269 |
| Firecracker | 1.19.0 | 6.18.71 | 1000 | 874.192 |
| QEMU | 10.2.1 | 6.18.71 | 1000 | 408.413 |
| Cloud Hypervisor | 55.0 | 6.18.71 | 1000 | 259.452 |
| libkrun | 2.0.0 | 6.18.71 | 1000 | 834.281 |
| BoxLite | 0.18.0 | 6.12.87 | 0 | 7732.875 |
| SmolVM | 1.46.2 | 6.18.67 | 0 | 17231.095 |
| Bubblewrap | 0.11.1 | 7.3.0-23-generic | 1000 | 59.031 |
| crun | 1.21 | 7.3.0-23-generic | 0 | 65.362 |
| runc | 1.4.0-0ubuntu1 | 7.3.0-23-generic | 0 | 101.877 |
| gVisor | release-20261229.0 | 4.19.0-gvisor | 0 | 275.906 |

## Node.js

Every measured session reported executable SHA-256 `4b59b8e3f3fc8e01b0ae306bc62a5e1ab33f5dd3b37e48de6af0da6a75b7d5aa`.

### Virtual machines

| Runtime | First task | Warm task | Edit and test | PSS | Teardown |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bloodbox DAX | 310.818 / 715.440 | 69.383 / 82.733 | 214.755 / 250.882 | 160.33 / 165.71 | 37.853 / 48.869 |
| Bloodbox | 457.348 / 531.952 | 57.450 / 82.545 | 164.088 / 203.503 | 206.94 / 210.96 | 29.685 / 43.456 |
| Cloud Hypervisor | 1035.580 / 3993.728 | 52.064 / 71.067 | 158.222 / 190.690 | 188.07 / 188.07 | 25.529 / 44.439 |
| QEMU | 2333.867 / 3486.344 | 55.191 / 72.035 | 163.012 / 191.071 | 219.52 / 219.72 | 26.875 / 33.645 |
| BoxLite | 2601.760 / 3451.984 | 73.255 / 368.440 | 230.096 / 541.483 | 245.26 / 245.64 | 54.273 / 60.009 |
| Firecracker | 2987.637 / 3815.714 | 55.212 / 356.663 | 171.761 / 473.743 | 177.90 / 177.95 | 71.070 / 99.836 |
| SmolVM | 3244.235 / 6712.569 | 68.727 / 228.434 | 210.306 / 376.822 | 248.91 / 250.67 | 522.437 / 614.198 |
| microsandbox | 3517.432 / 4288.045 | 86.506 / 358.516 | 311.723 / 587.407 | 214.52 / 215.47 | 184.460 / 283.315 |
| libkrun | 4615.274 / 5242.770 | 55.820 / 317.992 | 168.581 / 440.233 | 177.09 / 177.16 | 68.517 / 89.111 |

### Other isolation models

| Runtime | First task | Warm task | Edit and test | Teardown |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 85.321 / 113.869 | 71.195 / 80.020 | 219.256 / 237.741 | 1.408 / 3.551 |
| crun | 93.734 / 115.513 | 74.362 / 87.167 | 224.127 / 260.664 | 3.577 / 4.128 |
| runc | 127.517 / 168.309 | 71.803 / 108.092 | 225.331 / 316.303 | 7.825 / 16.671 |
| gVisor | 386.443 / 676.643 | 270.880 / 515.832 | 839.173 / 1546.329 | 24.019 / 64.863 |

### Block comparisons

| Bloodbox profile | Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | --- | ---: | ---: |
| Bloodbox | First task | Cloud Hypervisor | 2.26× | 4/4 |
| Bloodbox DAX | First task | Cloud Hypervisor | 3.33× | 4/4 |
| Bloodbox | Warm task | Cloud Hypervisor | 0.91× | 0/4 |
| Bloodbox DAX | Warm task | Cloud Hypervisor | 0.75× | 0/4 |
| Bloodbox | Edit and test | Cloud Hypervisor | 0.96× | 1/4 |
| Bloodbox DAX | Edit and test | Cloud Hypervisor | 0.74× | 0/4 |
| Bloodbox | PSS | libkrun | 0.86× | 0/4 |
| Bloodbox DAX | PSS | libkrun | 1.10× | 4/4 |
| Bloodbox | Teardown | Cloud Hypervisor | 0.86× | 0/4 |
| Bloodbox DAX | Teardown | Cloud Hypervisor | 0.67× | 0/4 |

### Runtime details

Preparation is the median first-task time of the extra unmeasured launch in each block. It can include layer setup inside the runtime. Archive construction and image imports performed ahead of this launch are outside this interval.

| Runtime | Version | Kernel reported in sandbox | UID | Preparation (ms) |
| --- | --- | --- | ---: | ---: |
| Bloodbox | 0.3.0 | 6.18.71 | 1000 | 472.775 |
| Bloodbox DAX | 0.3.0 | 6.18.71 | 1000 | 483.303 |
| microsandbox | 0.8.7 | 6.12.118 | 0 | 3681.383 |
| Firecracker | 1.19.0 | 6.18.71 | 1000 | 2780.679 |
| QEMU | 10.2.1 | 6.18.71 | 1000 | 2372.028 |
| Cloud Hypervisor | 55.0 | 6.18.71 | 1000 | 1154.785 |
| libkrun | 2.0.0 | 6.18.71 | 1000 | 4618.818 |
| BoxLite | 0.18.0 | 6.12.87 | 0 | 11746.824 |
| SmolVM | 1.46.2 | 6.18.67 | 0 | 30311.760 |
| Bubblewrap | 0.11.1 | 7.3.0-23-generic | 1000 | 81.359 |
| crun | 1.21 | 7.3.0-23-generic | 0 | 87.819 |
| runc | 1.4.0-0ubuntu1 | 7.3.0-23-generic | 0 | 132.479 |
| gVisor | release-20261229.0 | 4.19.0-gvisor | 0 | 361.806 |

## GCC

Every measured session reported executable SHA-256 `b12d612d7864e24b21f967e051c3fba6697727ef7a4274b11b8ff78838d965d7`.

### Virtual machines

| Runtime | First task | Warm task | Edit and test | PSS | Teardown |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bloodbox DAX | 313.561 / 1190.932 | 78.977 / 94.693 | 170.680 / 203.311 | 94.84 / 101.20 | 29.624 / 48.438 |
| Bloodbox | 452.344 / 2077.940 | 65.163 / 77.329 | 139.964 / 165.111 | 83.28 / 86.98 | 21.797 / 41.496 |
| Cloud Hypervisor | 743.962 / 871.261 | 62.031 / 76.477 | 137.210 / 160.446 | 108.07 / 108.07 | 21.393 / 33.755 |
| QEMU | 1515.185 / 1734.284 | 64.398 / 87.226 | 141.753 / 183.623 | 137.57 / 137.75 | 25.693 / 39.674 |
| BoxLite | 2213.663 / 2884.165 | 83.731 / 115.074 | 192.102 / 256.722 | 157.97 / 158.40 | 53.995 / 55.252 |
| Firecracker | 2518.083 / 3038.582 | 61.940 / 78.499 | 138.862 / 172.709 | 80.84 / 80.85 | 41.834 / 52.795 |
| libkrun | 2834.772 / 3411.427 | 64.727 / 76.352 | 141.725 / 161.528 | 96.87 / 96.88 | 43.403 / 61.345 |
| microsandbox | 3372.118 / 5031.915 | 97.531 / 133.072 | 279.051 / 340.486 | 125.64 / 126.31 | 143.128 / 255.441 |
| SmolVM | 5718.599 / 10054.079 | 76.310 / 96.374 | 169.734 / 216.130 | 178.49 / 179.83 | 458.999 / 572.604 |

### Other isolation models

| Runtime | First task | Warm task | Edit and test | Teardown |
| --- | ---: | ---: | ---: | ---: |
| Bubblewrap | 98.926 / 106.258 | 83.053 / 93.913 | 180.474 / 202.217 | 1.635 / 3.565 |
| crun | 102.334 / 115.781 | 84.449 / 99.600 | 181.244 / 227.946 | 3.490 / 7.702 |
| runc | 140.559 / 175.315 | 80.685 / 105.599 | 173.439 / 222.827 | 7.723 / 16.087 |
| gVisor | 312.949 / 379.779 | 221.706 / 296.496 | 524.226 / 702.681 | 16.035 / 33.353 |

### Block comparisons

| Bloodbox profile | Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |
| --- | --- | --- | ---: | ---: |
| Bloodbox | First task | Cloud Hypervisor | 1.64× | 4/4 |
| Bloodbox DAX | First task | Cloud Hypervisor | 2.37× | 3/4 |
| Bloodbox | Warm task | Firecracker | 0.95× | 1/4 |
| Bloodbox DAX | Warm task | Firecracker | 0.78× | 0/4 |
| Bloodbox | Edit and test | Cloud Hypervisor | 0.98× | 1/4 |
| Bloodbox DAX | Edit and test | Cloud Hypervisor | 0.80× | 0/4 |
| Bloodbox | PSS | Firecracker | 0.97× | 0/4 |
| Bloodbox DAX | PSS | Firecracker | 0.85× | 0/4 |
| Bloodbox | Teardown | Cloud Hypervisor | 0.98× | 1/4 |
| Bloodbox DAX | Teardown | Cloud Hypervisor | 0.72× | 1/4 |

### Runtime details

Preparation is the median first-task time of the extra unmeasured launch in each block. It can include layer setup inside the runtime. Archive construction and image imports performed ahead of this launch are outside this interval.

| Runtime | Version | Kernel reported in sandbox | UID | Preparation (ms) |
| --- | --- | --- | ---: | ---: |
| Bloodbox | 0.3.0 | 6.18.71 | 1000 | 529.668 |
| Bloodbox DAX | 0.3.0 | 6.18.71 | 1000 | 588.027 |
| microsandbox | 0.8.7 | 6.12.118 | 0 | 3806.937 |
| Firecracker | 1.19.0 | 6.18.71 | 1000 | 2811.011 |
| QEMU | 10.2.1 | 6.18.71 | 1000 | 1559.027 |
| Cloud Hypervisor | 55.0 | 6.18.71 | 1000 | 794.836 |
| libkrun | 2.0.0 | 6.18.71 | 1000 | 2896.033 |
| BoxLite | 0.18.0 | 6.12.87 | 0 | 78698.450 |
| SmolVM | 1.46.2 | 6.18.67 | 0 | 191654.918 |
| Bubblewrap | 0.11.1 | 7.3.0-23-generic | 1000 | 101.335 |
| crun | 1.21 | 7.3.0-23-generic | 0 | 101.787 |
| runc | 1.4.0-0ubuntu1 | 7.3.0-23-generic | 0 | 168.444 |
| gVisor | release-20261229.0 | 4.19.0-gvisor | 0 | 344.588 |
