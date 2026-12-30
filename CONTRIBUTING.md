# Contributing to Bloodbox

Bloodbox is experimental. Use a private development machine with trusted inputs. For a suspected security issue, follow the [private reporting instructions](SECURITY.md).

## Reproduce a problem

Include the release tag or commit, host OS and architecture, guest profile, vCPU count and memory. Start with a fresh guest and a small, synthetic workspace. Show the command or API call, what you expected and the output you observed.

Remove identifying paths, usernames, credentials and private addresses. Leave out snapshots, disks, process dumps, environment listings and private source code.

## Test a change

Follow the [quick start](README.md#start-a-vm) on the platform you changed. Add a focused regression test. If a change affects live state, check the original VM, a fork and a restored checkpoint independently.

| Scope | Checks |
| --- | --- |
| Linux base build | `make test` |
| Node, Bun and TypeScript on Linux | `make check-js` with the tools installed |
| Additional Linux guests and devices | [Build the profiles](docs/machines.md#build-profiles), then run `make verify` |
| Apple silicon | `make setup` and `make test` on a Mac with hardware virtualization |

Report test failures and skips, including profiles you could not run. The [verification guide](docs/testing.md) covers individual workloads.

## Share performance results

Use the [benchmark harness](bench/README.md#reproduce-the-comparison) and write new runs under `build/`. Keep the checked-in reference measurements intact. Compare the same guest, resources and workload. Include sample counts, median and tail latency, memory accounting and any differences in isolation or durability. Review raw results for identifying data before sharing them.

## Submit a patch

Explain the behavior change and how you tested it. Keep unrelated refactors and generated binaries out of the patch. Check the [file-specific license terms](README.md#license) before contributing.

Open a pull request against `main`. Direct pushes are blocked. The `static` and `guests` checks must pass on the latest `main`, and review threads must be resolved. Pull requests are squashed, so the title becomes the commit subject. A maintainer has to approve CI runs for contributors from outside the project.

Follow the [code of conduct](CODE_OF_CONDUCT.md).
