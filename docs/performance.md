# Performance

<!-- toc -->
- [Structure your work](#structure-your-work)
- [Cached startup](#cached-startup)
- [Faster system calls](#faster-system-calls)
- [Many small calls](#many-small-calls)
- [Prepare the first command](#prepare-the-first-command)
- [How forks get their memory](#how-forks-get-their-memory)
  - [Prepare memory yourself](#prepare-memory-yourself)
- [Use less memory](#use-less-memory)
- [Measure](#measure)
<!-- /toc -->

Bloodbox is fast without any settings. This page explains where the time goes, how to structure your work, and what the tuning options do. Numbers without a link are from the [test host](status.md), a virtual machine with an AMD EPYC 7763. Yours will differ, so measure your own job from start to finish.

## Structure your work

These habits matter more than any option:

1. **Prepare once, copy often.** Install dependencies in one VM, then use a [fork](forks.md), [template](forks.md#templates) or [snapshot](snapshots.md). A fork and its first command take about 26 ms for Alpine and 34 ms for Node.
2. **Send fewer requests.** [`exec_many`](commands.md#several-commands-at-once) and [`run_steps`](commands.md#combine-files-and-commands) do a whole sequence in one.
3. **Keep interpreters alive.** A [cell](commands.md#live-interpreters) in a running Python takes well under a millisecond of overhead. Starting Python takes tens.
4. **Remember slow steps.** [Remembered commands](remember.md) turn a repeated `npm install` into a few dozen milliseconds.
5. **Give the VM enough memory.** A guest that runs short reads its programs from the image again and again.

## Cached startup

The first launch of an image boots a kernel and stores the state right after it. Later launches with the same image, memory size and CPU count copy that state, which takes about 23 ms, or 27 ms if the host has no free huge pages.

The cache is in `state/.boot.*`. It is used for images with one disk and up to 512 MiB of memory. A changed kernel, guest or image replaces it, and you can delete it at any time. Partly used memory is prepared in small steps as later commands need it.

The first boot runs `cat`, `sed`, `grep` and `ls` once, so they are already in memory. Loading these tools costs about 2 MiB in an idle Ubuntu VM. The [first coding loop](status.md#first-coding-loop) still needs new pages, so it takes longer than repeating the same commands. If an image contains `node` or `python3`, the first boot also starts it once, so its files are already in memory. The first `node -e` then takes about 170 ms instead of 490, and the first `python3 -c` 105 instead of 235. In exchange, an idle Node VM uses about 71 MiB instead of 18, and saving it takes longer.

| `boot` | Command line | Effect |
| --- | --- | --- |
| `"auto"` | | Use the cache, with these programs loaded |
| `"lean"` | `--lean` | Use the cache with only the shell loaded. Good if most VMs stay idle |
| `"cold"` | `--cold` | Boot a new kernel, about 80 ms |

> [!NOTE]
> VMs from the same cache share the random choices the guest kernel made at boot, such as its memory layout. Random number generators and clocks are renewed in each VM. Someone who learns kernel addresses in one VM knows them in the others. Use `cold` if that matters to you.

## Faster system calls

`mitigations="off"`, or `--no-mitigations`, boots the guest kernel without its defences against speculative execution attacks. Small commands get 15 to 20 percent faster, and a loop of five commands 20 to 25 percent.

This weakens the barrier between a program in the guest and the guest's own kernel. The host keeps its defences. Use it only when everything in the VM belongs to one trust domain.

## Many small calls

If your program makes many small file calls in a row, let the guest wait actively for the next one:

```python
from bloodbox import Box

with Box("alpine", transport="shared", burst_us=64) as vm:
    vm.write("counter", "0")
    print(vm.info()["burst_us"])  # => 64
```

After each `read`, `write` or `ping`, the virtual CPU stays ready for up to 64 µs. The range is 0 to 128, and the default is 0. This costs CPU time on the host and only helps if the next call comes at once. A model that thinks for seconds gains nothing.

It needs one CPU and the built-in kernel, without a volume, link or Docker. Compare latency and CPU time with `python3 bench/bursts.py`. JavaScript has [its own option](javascript.md#faster-small-calls) for the client side.

## Prepare the first command

A new copy shares its memory with the original and maps pages as it touches them. A large program touches many, so its first run is slower than the next. If you know what will run first, tell Bloodbox. It runs it in a discarded copy, remembers the pages and prepares them in every new copy:

```python
vm.write("status", "ready")
with vm.template(warmup="cat status") as template:
    with template.branch() as child:
        print(child.read("status"))  # => ready
```

`warmup` also works for [snapshots](snapshots.md#make-opening-faster), but not in a VM with a link or `allow_hosts`. It does not change the state you copy. `warmup_op` runs a `shell`, `python` or `javascript` cell instead of a command. `precise=False` makes the preparation cheaper and the list coarser.

For more than one call, pass a function to `trained`:

```python
vm.write("status", "clean")

def exercise(trial):
    trial.write("status", "probe")
    return trial.exec("grep -q probe status")

with vm.template() as template, template.trained(exercise) as ready:
    with ready.branch() as child:
        print(child.read("status"))  # => clean
```

It works for full systems and [clusters](clusters.md#copy-a-cluster) too, but not for a single VM with a link. Exceptions and failed results reject the training. Effects outside the VM do happen, so use a harmless exercise.

For an image that you always use in the same way, `./bloodbox tune alpine --warmup 'printf ready'` stores a profile, and `--clear` removes it. Small guests also learn from recent runs by themselves. `observe=False` turns that off.

`info()` shows what was prepared in `prefetch`, `hint_pages`, `hint_us`, `observed_pages` and `tuned`. All of this needs a host whose KVM can prepare mappings. `prefetch=False` turns it off.

## How forks get their memory

| `restore` | Behaviour | Good for |
| --- | --- | --- |
| `"shared"` | Pages stay shared until they change | Many idle forks, little memory |
| `"copy"` | The saved memory is copied at the start | Few forks with a lot of work |
| `"auto"` | Decides by size | Everything else |

`auto` copies up to 96 MiB, or 20 MiB if the host is short of huge pages, and shares anything larger as well as reusable workers. A direct `fork()` of a VM from the startup cache copies up to 96 MiB in both cases.

A shared fork with 96 MiB to 1 GiB can [change to a copy](design.md) during a long command, which then takes as much memory as was saved. Above 256 MiB, this only happens if eight times as much memory is free in huge pages. `"shared"` prevents it.

### Prepare memory yourself

These calls need Linux and `info()["prefetch"]`. They run nothing in the guest:

| Situation | Call |
| --- | --- |
| A new VM is about to fill a lot of memory | `vm.populate_memory(256, workers=4)` |
| An opened VM is about to read most of its memory | `vm.prefetch_memory(max_mib=512, workers=2)` |
| An opened VM is about to change most of its memory | `vm.prepare_writes(max_mib=8192, workers=8)` |

They take real memory from the host, up to the size you name, and can make things slower if the guest then does something else.

- `populate_memory` takes an optional `offset_mib`. If it fails, part of the range may already be allocated.
- `prepare_writes` skips saved pages that are not in the cache of the host. `resident_only=False` reads them too. A dense copy needs up to 128 MiB of temporary address space, and later rewinds and saves can take longer.
- `prefetch_memory` includes pages that are not cached, unless you pass `resident_only=True`. It uses at most as many workers as the VM has CPUs.

The replies count the work in `populated_kib`, `prefetched_kib`, `private_kib` and `skipped_kib`.

For the common case, no call is needed. While a command fills new memory, Bloodbox recognises it and [prepares up to 32 MiB at a time](design.md). This is off while a savepoint is open, with a balloon, or with a `limits` memory limit below the size of the guest. `ram_readahead=False` turns it off, and `True` ignores the limit. `readahead_scans`, `readahead_us` and `readahead_kib` in `info()` count its work.

## Use less memory

An idle Alpine VM takes about 16 MiB of host memory, whatever its configured size.

| Measure | Effect |
| --- | --- |
| [`park`](snapshots.md#park-a-vm) | Frees everything while a VM waits |
| `vm.trim()` | Returns free guest memory to the host now |
| `vm.trim(share_kernel=True)` | Also shares the unchanged kernel code between VMs. Run `make density` first. For new VMs with one CPU, without volume, link or Docker |
| `restore="shared"` | Keeps forks small |
| [`IMAGE-dax`](images.md#map-an-image-directly) | Shares program files between VMs |
| `boot="lean"` | Leaves the interpreter out |
| `vm.balloon(48, wait_ms=15000)` | Asks a guest with the distribution kernel to give up 48 MiB. Zero gives them back |

Guests also report free memory on their own. For new VMs above 8 GiB this is off, because the first report can block a fork for long. `page_reporting=True` or `False` decides for you. A guest can refuse a balloon or take memory back under pressure, so check `info()["balloon"]`, whose values are in pages of 4 KiB. For a full system, call `console()` or `keep_running()` while the balloon changes. An open mark limits what can be returned.

To measure memory, use the proportional set size (PSS) of the process or a cgroup. Counters of returned pages can include the same page more than once.

## Measure

`elapsed_us` in each reply is the time in the controller. [`metrics()`](vms.md#metrics) shows CPU time and the exits to KVM. The [benchmark guide](../bench/README.md) has the harness for comparisons with other runtimes.

When you compare two options, alternate between them, use new VMs, and include the preparation. Look at slow outliers as well as the median.

<!-- nav -->

---

← [Cookbook](cookbook.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Troubleshooting](troubleshooting.md) →

<!-- /nav -->
