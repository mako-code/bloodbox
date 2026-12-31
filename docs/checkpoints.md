# Reuse a machine safely

[← Bloodbox](../README.md) · [Savepoints](#nested-savepoints) · [Templates](#prepare-many-independent-evaluations) · [Sessions](#reusable-sessions) · [Snapshots](#durable-snapshots) · [Disks](#data-volumes-and-raw-disks) · [Idle memory](#reclaim-idle-memory)

A Linux checkpoint includes vCPU state, RAM, interrupt controllers, device queues and the private writable disks. A resident Python interpreter, a half-read process pipe or a PostgreSQL connection inside the VM can resume at the same point. Every vCPU and device worker has to stop before the VMM can change mappings or capture state.

**Keep every branch in the same trust domain as its source.** Guest credentials, user-space random state and other sensitive data can be duplicated. Checkpoints are local plaintext state for a trusted controller. They are unsuitable for untrusted imports, cross-tenant reuse or migration between arbitrary hosts. See [clone identity and clocks](design.md#clocks-and-clone-identity).

## Pick the rollback boundary

| Operation | State retained | Use it for |
| --- | --- | --- |
| `vm.mark()`, `rewind()`, `unmark()` | One volatile point in a live VM | Repeated tests without a new VM or file publication |
| `vm.attempt()` | Rewind unless explicitly committed on a clean exit | A speculative group of calls |
| `vm.savepoint()` | Up to 16 nested undo levels alongside a public mark | Keep good edits while trying alternatives inside one session |
| `vm.trial(cmd)` | Always undo the guest changes after one command | Scoring candidates without retaining side effects |
| `vm.patch`, `apply`, `exec_many`, `run_steps` | Private undo point, independent of the public mark | Checked edits and grouped commands |
| `vm.fork()` | Independent VM that can outlive its parent | One competing change |
| `vm.template()` | Private checkpoint in memory or an unlinked file | Many branches of one preloaded environment |
| `vm.seal_template()` | Convert the initial RAM to a shared template once | Branch a large live Linux build without a second copy of RAM |
| `seed.sessions(n)` | A prepared set of workers, each rewound after use | Bounded interactive attempts by one trusted controller |
| `vm.snapshot(name)` | Named on-disk checkpoint | Return later, even after the controller exits |
| `vm.park(name)` | Named checkpoint, release the live VM | Wait for a person, model or external event |
| `vm.save_volume(name)` or `system.save_disk(name)` | A standalone disk, without RAM or processes | Hand off data to another OS or boot from a changed root |

Undo affects the VM only. It cannot retract output, change a sibling, modify a previously published file or recall a packet. The controller's own variables, parsed JSON and buffers stay where they were. A detached endpoint on a fork preserves the NIC and its guest-side state. Private host socket queues are external. Single-VM rollback cannot make two independent endpoints consistent.

## Repeated tests

```python
from bloodbox import Box

with Box() as vm:
    vm.write("counter", "0")
    with vm.attempt() as attempt:
        vm.write("counter", "1")
        if vm.exec('test "$(cat counter)" = 1')["ok"]:
            attempt.commit()
    assert vm.read("counter") == "1"
    result = vm.trial("echo 7 >counter && cat counter")
    assert result["ok"] and result["stdout"] == "7\n"
    assert vm.read("counter") == "1"
```

An attempt holds the session lock until exit. A raised exception cancels an earlier `commit()`. A second public mark fails until the first is released. `rewind()` keeps the mark for another attempt. `unmark()` discards it and keeps the current state. On a restored VM with no public mark, `rewind()` returns to the original backing checkpoint. A fresh VM without a mark has nowhere to rewind.

A VM with a linked NIC or active terminal cannot always take an implicit undo point. Stop the terminal or work on an independent branch if an operation refuses to proceed. When the VMM cannot complete a rollback safely, consider the session lost and start a fresh branch. Ordinary nonzero exits and recoverable guest deadlines are separate from controller failures.

## Nested savepoints

Use a savepoint when a tool needs several calls to evaluate a change. The inner block can discard its own work or keep it in its parent. The outer block still decides whether any of the changes survive.

```python
from bloodbox import Box

with Box("alpine", checkpoints=True) as vm:
    vm.write("plan", "base")
    vm.mark()
    with vm.savepoint() as outer:
        vm.write("plan", "first")
        with vm.savepoint():
            vm.write("plan", "rejected")
        assert vm.read("plan") == "first"
        with vm.savepoint() as inner:
            vm.write("plan", "accepted")
            inner.commit()
        outer.commit()
    assert vm.read("plan") == "accepted"
    vm.rewind()
    assert vm.read("plan") == "base"
    vm.unmark()
```

The Python context holds the session lock. Use `async with vm.savepoint() as decision` with `AsyncBox`. Call `decision.commit()` without `await`. An exception or cancellation rolls back the level even if you called `commit()` earlier. Other clients can manage the stack directly.

| Action | Python | JavaScript | JSON Lines or MCP |
| --- | --- | --- | --- |
| Push | `ticket = vm.create_savepoint()` | `const ticket = await vm.createSavepoint()` | `savepoint` returns `ticket` |
| Undo and pop | `vm.rollback(ticket)` | `await vm.rollback(ticket)` | `rollback` with `ticket` |
| Keep and pop | `vm.release(ticket)` | `await vm.release(ticket)` | `release` with `ticket` |

Finish the newest ticket first. A stale ticket or a 17th level fails without changing the stack. Inspect `info` for `savepoint_depth`. Keep each ticket in the session that issued it. A branch or durable snapshot retains the visible guest state and starts with an empty stack when opened. Finish all levels before using `rewind` or `unmark`. A Linux `trial` or `run_steps` operation can still use a private rollback point at the depth limit. The client-side `batch(atomic=True)` consumes one user level. Budget memory for every version of a page and storage for every changed disk block.

Linux shares unchanged pages with older levels in the same VM. VM memory, registers, virtual devices and disposable disks participate in rollback. Use a separate machine for work that needs its own clock, parallel execution or an independent lifetime.

On Linux, `vm.info()` reports the following totals for open user savepoints. An ordinary mark, temporary transaction and the live machine itself are outside these counters.

| Counter | What it counts |
| --- | --- |
| `savepoint_memory_bytes` | Copied RAM and bookkeeping, including CPU state, page indexes and disk range tables. |
| `savepoint_shared_bytes` | RAM represented by references and partial-page records, measured as whole saved pages minus their allocated payload. |
| `savepoint_disk_bytes` | New private disk bytes for memory-backed disks. File-backed layers report filesystem blocks, which can overlap across reflinks. |
| `savepoint_disk_shared_bytes` | Memory-backed disk bytes reused from older layers. File-backed sharing is unknown and contributes zero. |

These are logical storage counts. Use process PSS and a dedicated cgroup for live host memory. The counters return to zero when the last user ticket closes.

## Prepare many independent evaluations

Each `branch()` starts a fresh KVM instance. Untouched contents remain shared. New writes are private. Closing the template prevents further branches from that handle. Existing children remain usable.

The default `vm.template(storage="memory")` uses a memfd sealed against writes, expansion and truncation. For a large root disk on a reflink-capable filesystem, try `vm.template(storage="file")` or `vm.fork(storage="file")`. The VMM stages a private checkpoint, opens it read-only and unlinks it before use. Its storage is reclaimable through the host page cache. The handle can outlive the source VM, but it does not survive closing the last reference. Use `snapshot` for a durable name. File-backed templates depend on the trusted operator and private state directory, like named snapshots. The file descriptor has no kernel write seals. Space and latency depend on the filesystem's clone support.

```python
from bloodbox import Box

with Box() as vm:
    vm.write("initial", "start")
    with vm.template(warmup="cat initial") as seed:
        with seed.pool(2, probe="test -s initial", warmup=None) as pool:
            with pool.acquire(timeout=10) as child:
                child.write("initial", "mine")
                assert child.read("initial") == "mine"
        with seed.rollouts(2) as workers:
            results = workers.map(["cat initial && echo a >initial", "cat initial"])
            assert [r["stdout"] for r in results] == ["start", "start"]
```

- **Single-use pool.** `pool.size` is the target and `pool.available` counts prepared machines. Each checked-out VM is destroyed on release. Replacements are prepared in the background. An optional probe runs in every new branch. After a successful probe, the branch rewinds and then executes the pool's warmup command. That final warmup **persists** in the checked-out VM. Its default is `:` for agent guests. Use `None` for an untouched branch. A system probe must be a trusted callback. A failed probe discards the branch.
- **Rollouts.** A fixed set of 1–256 dedicated workers returns each VM to its mark before returning the result. A broken worker is discarded without replaying the submitted command. `run` accepts one script, `map` returns an ordered list, and `imap` bounds the number of outstanding evaluations. Select `language="exec"`, `"shell"`, `"python"` or `"javascript"`. Rollout warmups are speculative and undone. A worker is only for the same trusted workload.
- **Plans.** `workers.steps(requests, changes=True)` returns an outcome with replies, an optional [change set](agents.md#export-a-change) and rewind timing. `plans` evaluates multiple such sequences. Changes are captured before rollback. Lifecycle requests do not belong inside a plan.

With asyncio use `async with await vm.template() as seed` and `async with await seed.pool(2) as pool`. Acquire with `async with pool.acquire(timeout=10) as child`. Async probes can await tool calls. `await seed.map(items, callback, concurrency=4)` runs a callback in fresh branches. `async with await seed.rollouts(2) as workers` exposes async `run`, `map`, `steps` and `plans`. Cancelling an in-flight rollout stops the group.

### Seal live RAM once

On Linux, choose `seedable=True` before booting a large agent when you expect to capture a single common starting point. At capture the VMM stops every vCPU, writes CPU and device records, switches the source to a [private mapping](https://man7.org/linux/man-pages/man2/mmap.2.html) and applies [file seals](https://man7.org/linux/man-pages/man2/F_GET_SEALS.2const.html). The source and its children now copy RAM pages only on write. The controller checks all four seals before returning the template.

```python
from bloodbox import Box

with Box("alpine", memory=192, seedable=True) as vm:
    vm.shell("stage=compiled")
    with vm.seal_template() as seed:
        vm.shell("stage=tested")
        with seed.branch() as other:
            assert other.shell("echo $stage")["stdout"] == "compiled\n"
    assert vm.shell("echo $stage")["stdout"] == "tested\n"
    vm.rewind()
    assert vm.shell("echo $stage")["stdout"] == "compiled\n"
```

Use `async with await vm.seal_template() as seed` in asyncio. Finish any mark or savepoint first. Sealing works once on a fresh agent with no external volumes, network link, sparse slots or forced huge pages. The returned template has `storage="memory"`. Closing it leaves live branches intact. An error after the mapping switch stops the VM. The controller reports `running=false` in that case.

**Measure the whole job.** There is no guest RAM copy at capture. Boot and the initial writes use shared file pages, and the next access in the source can fault again. That can outweigh the capture savings. For frequent captures, a trained template, a full system or a disk-backed branch, use `vm.template()`.

### Templates in Node and Bun

Run `make node-templates` to build the local descriptor bridge. The usual build includes it when Node headers are available. For separately installed headers, set `NODE_INCLUDE` to the directory containing `node_api.h`. The module uses Node-API and works with Node and Bun. Neither runtime is needed to build the VMM.

```js
import { Box } from "./sdk/bloodbox.mjs"

const source = await Box.open("alpine", {checkpoints:true})
let seed
try {
  await source.write("status", "ready")
  seed = await source.template({storage:"file"})
} finally { await source.close() }
try {
  const child = await seed.branch()
  try { console.log(await child.read("status")) }
  finally { await child.close() }
} finally { seed.close() }
```

Linux defaults to memory when the bridge is present and the guest has no external volumes. The file path works on Linux even without the module. Specify `storage:"memory"` to require a sealed memory template. Pass `seedable:true` at boot and call `await source.sealTemplate()` for in-place sealing. Use `await source.fork()` for a single child. Close every child independently. On Apple silicon, private templates use `checkpoints:true`, the descriptor bridge and file storage.

## Reusable sessions

Use `sessions` when the next tool depends on the last answer. A worker boots once, takes a private mark, runs the optional readiness probe and rewinds. Each checkout gets a fresh handle to a ready worker.

```python
from bloodbox import Box

with Box() as vm:
    vm.write("input", "6")
    vm.checked("shell", source="factor=7")
    with vm.template() as seed, seed.sessions(1, probe="test -s input") as pool:
        for expected in (42, 42):
            with pool.acquire(timeout=10) as child:
                n = int(child.read("input"))
                answer = child.shell(f"echo $(({n} * factor))")["stdout"]
                assert int(answer) == expected
                child.write("input", "99")
                child.checked("shell", source="factor=0")
```

The second checkout sees the original file and shell. Releasing a worker waits for rollback. The pool owns its public mark and lifecycle, so use `savepoint()` or `trial()` for undo within a checkout. Guest errors returned as values leave the worker eligible for reuse. An exception leaving the block, cancellation, a closed controller or a failed reset retires the worker. A replacement starts from the original template. The pool never reruns an attempted tool.

Use `async with await seed.sessions(2) as pool` and `async with pool.acquire(timeout=10) as child` with asyncio. The timeout covers waiting for available capacity. Choose 1–256 workers with no private network link. Use a running agent, including a full system with a connected service. The default probe runs `:`. A callback can check a prepared interpreter or service and `probe=None` skips the probe command.

Node and Bun use `pool.run` for a scoped checkout. The pool retains its own template reference so it can replace a worker even after both the original template and source close.

```js
import { Box } from "./sdk/bloodbox.mjs"

const source = await Box.open("alpine", {checkpoints:true})
let pool
try {
  await source.write("answer", "6")
  const seed = await source.template()
  try { pool = await seed.sessions({size:2, probe:"test -s answer"}) }
  finally { seed.close() }
} finally { await source.close() }

try {
  const answers = await Promise.all([7, 8, 9].map(n => pool.run(async vm => {
    const base = Number(await vm.read("answer"))
    await vm.write("answer", String(base * n))
    return vm.read("answer")
  }, {timeout_ms:5000})))
  if (answers.join(",") !== "42,48,54") throw new Error("Unexpected session state")
} finally { await pool.close() }
```

`timeout_ms` bounds the wait for capacity. Pass `signal` to `run` to cancel a waiting or active checkout. Cancelling an active callback retires its VM. Other JavaScript work in the callback may still run. For manual ownership use `const lease = await pool.acquire()`, access `lease.vm` and finish with `await lease.close()` or `await lease.discard()`. Closing the pool rejects waiting calls and aborts active machines.

**Keep this pool inside one trust domain.** Session, process and stream handles expire on release. This is a safeguard for the trusted host program, which still controls the underlying process. Forked VMs, saved files and external effects survive rollback. Use a fresh machine when a different trust boundary is needed.

### Apple silicon

On [Apple silicon](../macos/README.md), open a disposable VM with `Box("alpine", checkpoints=True)`. The Python SDK uses private read-only file descriptors over a local Unix socket to capture the machine. `vm.template()` defaults to `storage="file"`. The guest can have running processes and unread output. A template can outlive the source and each branch can outlive the template. Closing the last reference releases unnamed state. Anyone with these descriptors can read the entire guest. Protect them as carefully as a named snapshot.

`vm.fork()` uses this path on a compatible controller. On older controllers the default fork creates a temporary named checkpoint and deletes it after opening the branch. Explicit `storage="file"` requests fail if private templates are unavailable. Native `trial` and template `rollouts` support fresh commands. A controller and guest with resident cell support also accept `language="shell"`, `"python"` and `"javascript"`. Install the matching interpreter in the guest image. Access-trace training and workspace change capture require Linux. A template captured from a child starts a new sharing group. See the M5 Max [timing and memory data](../macos/bench/results/templates-0.7.0.json) and [randomized lifetime test](../macos/bench/results/template-stress-0.7.0.json).

### Evaluate an edit and test it

Use `language="steps"` to score a write, a test and an inspection in one evaluation. A worker resets the machine before returning the result. It can reuse its mark on every call because only one evaluation owns that worker at a time. This saves the cost of making a second copy of the current state. The original seed and its siblings keep their data.

```python
from bloodbox import Box

def candidate(value):
    return [
        {"op": "write", "path": "answer", "data": str(value)},
        {"op": "exec", "cmd": 'test "$(cat answer)" = 42'},
        {"op": "read", "path": "answer"},
    ]

with Box() as source, source.template() as seed:
    with seed.rollouts(2, language="steps") as workers:
        rows = workers.map([candidate(41), candidate(42)], stop_on_error=False)
        assert [r["ok"] for r in rows] == [False, True]
        assert [r["results"][2]["stdout"] for r in rows] == ["41", "42"]
        assert all(r["rolled_back"] for r in rows)
    assert source.exec("test ! -e answer")["ok"]
```

`vm.trial(steps, language="steps")` is the standalone form. It preserves any existing public mark by taking a private one. The JavaScript equivalent is `await vm.trial(steps, {language:"steps"})`. Use `workers.steps(requests, changes=True)` instead if you need to export a diff before rollback. All three are for a single trust domain. A worker that cannot confirm rollback is retired without replaying the input.

## Durable snapshots

```python
from uuid import uuid4
from bloodbox import Box, Snapshot

base, next_name = ("checkpoint-" + uuid4().hex for _ in range(2))
with Box("ubuntu") as vm:
    vm.write("result", "first")
    vm.snapshot(base, track_changes=True)
    try:
        vm.write("result", "second")
        pending = vm.begin_snapshot(next_name)
        vm.write("result", "third")
        saved = pending.result()
        try:
            with saved.branch() as copy:
                assert copy.read("result") == "second"
            vm.restore(base)
            assert vm.read("result") == "first"
            assert any(s.name == base for s in Snapshot.list(image="ubuntu"))
        finally:
            saved.delete()
    finally:
        vm.delete(base)
```

`snapshot` normally returns only after storage synchronization. `durable=False` skips that guarantee for disposable checkpoints. `begin_snapshot` still captures synchronously at the call boundary. It stages a private file, then synchronizes and publishes it in a bounded background queue while the controller can continue or close. Wait for `pending.result()` or `await pending` to receive a `Snapshot` and surface any storage failure. With an async VM, first obtain the handle using `pending = await vm.begin_snapshot(name)`. Cancelling the wait does not revoke a publication.

Name components allow 1–48 ASCII letters, digits, underscores and hyphens. The combined filename must fit the filesystem limit. A checkpoint is scoped by image, memory, CPU topology, kernel, profile, link side, workspace and disk names. An existing name cannot be overwritten. Use `vm.snapshots()`, `Snapshot.list(image=...)`, `item.describe()` and `item.branch()` to avoid reproducing that configuration by hand. Deletion unlinks the name. An open child retains its backing file and can still rewind. A snapshot embeds its writable disks, while immutable images, kernels, initrds and project files must remain available with matching identities.

```sh
./bloodbox snapshot create alpine saved --setup 'printf hello >greeting'
./bloodbox snapshot verify alpine saved
./bloodbox snapshot run alpine saved 'cat greeting'
./bloodbox snapshot clone alpine saved another --setup 'printf world >greeting'
./bloodbox snapshot diff alpine another
./bloodbox snapshot list --image alpine
./bloodbox snapshot delete alpine another
./bloodbox snapshot delete alpine saved
```

Use unused names and the appropriate filters if the inventory has more than one matching configuration. `snapshot diff` compares the captured workspace with the original immutable input. It writes a patch to stdout and never applies it to the host.

### What gets written

Each named checkpoint can be restored independently of earlier checkpoints. The save strategy controls how much work is necessary to create it.

| `snapshot_method` | Source of RAM extents |
| --- | --- |
| `full` | Write current RAM, preserving sparse holes where possible |
| `kernel` | Reuse verified kernel text, write differences and other RAM |
| `backing` | Reflink the immutable backing RAM and write recorded changes |
| `previous` | Reuse matching prior extents and compare pages before writing |
| `tracked` | Reflink the preceding durable image and patch only the tracked changes |

`ram_written_bytes` counts RAM writes issued by the VMM. It excludes CPU and device records, disk data and internal filesystem work. `reflink` records successful clone reuse. A missing predecessor, mismatched identity or unsupported filesystem triggers a fallback. `incremental=False` forces a fresh RAM save and drops inherited page hints. `track_changes=True` opts a fresh compatible VM into dirty logging for the next save. Check the returned `tracking` flag. Marking or trimming ends tracking. Write protection can slow the intervening workload. Measure the entire edit, save and restore cycle when deciding whether to enable it.

## Remember slow commands

Agents and test runs often start many VMs with the same steps: write a manifest, install packages, build. A VM with `remember=True` keeps the state after a slow command. A later VM that arrives at the same command by the same steps loads this state and gets the saved output.

```python
from bloodbox import Box

with Box("node", memory=1024, allow_hosts=["registry.npmjs.org"], remember=True) as vm:
    vm.write("package.json", '{"dependencies": {"is-odd": "3.0.1"}}')
    result = vm.exec("npm install", remember=True, timeout_ms=110000)
    print(result["remembered"], result["stdout"])  # True from the second run on
```

JavaScript takes the same two options: `Box.open("node", {remember:true})` and `vm.exec(command, {remember:true})`.

The controller hashes the configuration of the VM and every later request that can change it, with all its input. The result belongs to this whole history, so a different file, command, variable or order runs the command again. Reading files and asking for information does not count. The history ends for the rest of the VM's life after a command that ran out of time, a rewind, a restore, a live process, an upload stream, a loopback connection and any other request the controller cannot repeat exactly. Commands then run as usual and nothing is kept.

Mark a command only if an earlier result is as good as a new one:

- **Network, time and random numbers are not part of the history.** A saved `npm install` returns the packages of that day. Pin versions, or leave the option out where fresh data matters.
- **Effects outside the VM do not happen again.** Do not mark a command that publishes, deploys or sends something.
- **Secrets stay on the host's disk.** The saved memory can contain variables, files and output of all earlier steps. The files are private to the operator, like every snapshot.

Only commands that succeed and take at least a second are kept, because saving costs time too. The files `state/.step.*` belong to the current boot of the host and are not synced to the disk. The limit is 8 GiB, or the number of MiB in `remember=4096`. Each file counts with all its blocks, also those it shares with others. A new VM with the option removes the least recently used results above its limit. Remove the files to forget everything. A changed image or kernel runs the command again.

`exec_bytes` cannot remember results, `exec` with `base64=True` can. The option needs Linux and a new agent VM without a snapshot, volume, private link or Docker. [Measurements](status.md#remembered-commands)

## Reduce first-use latency

A cold branch can make its first request expensive when it faults in a compiler or large live heap. There are several independent controls.

1. For a known hot command, use `vm.template(warmup="cat status")` or `vm.snapshot(name, warmup="...")`. The command runs in a discarded copy, leaving only a bounded list of page hints. `warmup_op` can also select a running `shell`, `python` or `javascript` cell. More precise tracing is the default. `precise=False` reduces the cost of collecting the plan.
2. For a multi-call scenario, use `with seed.trained(callback) as ready`. A trusted host callback exercises a disposable branch and returns normally, returns a successful reply or raises on failure. The original seed remains unchanged. This works for whole systems as well. Training requires a VM without a private link. The plan only takes effect on hosts with KVM prefetch.
3. For an existing restored VM that will scan most of its heap, use `vm.prefetch_memory(max_mib=512, workers=2)`. The VMM visits allocated checkpoint extents in address order. It skips sparse holes, MMIO, disks and CPU records. The budget limits submitted RAM bytes. `prefetched_kib` includes already-present translations. At most the smaller of the requested 1–32 workers and the VM's vCPU count participates. No guest instruction executes. Large scans benefit most. An idle branch can pay unnecessary CPU and mapping costs.
4. For a recurring clean environment, `./bloodbox tune alpine --warmup 'printf ready'` trains a local operator profile. `--clear` removes it. Compatible small guests can also generate automatic page hints from recent changes. `observe=False` disables automatic observation. `prefetch=False` disables translation hints.

A training callback can produce external effects through the controller. It must be trusted. Check `info()` for `prefetch`, `setup_us`, `hint_us`, `hint_pages`, `direct_hint_kib`, `observed_pages` and `tuned`. Compare both preparation and end-to-end response latency. Memory sharing, prefetch and fast writes favor different workloads.

On Linux, Node and Bun support the same multi-call exercise after `make node-templates`. Each `trained()` call starts a disposable branch with burst execution disabled for tracing. The returned template keeps its own reference to the original image, a sealed page list and the original branch settings. You can close the source and still use the result for fresh branches or sessions.

```js
import { Box } from "./sdk/bloodbox.mjs"
import { strict as assert } from "node:assert"

const source = await Box.open("alpine", {transport:"shared"})
let seed, trained, branch
try {
  await source.write("status", "clean\n")
  seed = await source.template()
  trained = await seed.trained(async trial => {
    await trial.write("status", "probe\n")
    return trial.exec("grep -q probe status")
  })
  seed.close()
  branch = await trained.branch()
  assert.equal(await branch.read("status"), "clean\n")
  const info = await branch.info()
  assert.equal(info.hint_pages, info.prefetch ? trained.trainedPages : 0)
} finally {
  await branch?.close()
  trained?.close()
  seed?.close()
  await source.close()
}
```

The callback runs once. Throw, return `false` or return a failed tool result to discard the plan. To train with coarse page tracking, pass `{precise:false}` as the second argument. Repeated training starts from the original guest state and produces independent plans. A read or write inside the callback can warm the host file cache. Include that work when evaluating a short-lived template.

### Cached startup

The first launch of an image, memory size and CPU count boots a kernel and saves the state right after boot in `state/.boot.*`. Later launches copy that state, which takes about 23 ms on the test host, or 27 ms if the host has no free huge pages. The cache applies to compact one-disk guests of up to 512 MiB. It is replaced when the kernel, guest or image changes, or when a later version of Bloodbox prepares it differently, and deleting it is always safe. After its first command, such a VM keeps partly used memory in small pages. The second command prepares the rest, which adds a few milliseconds once.

If the image has `node` or `python3`, the first boot also starts it once, so that its files are already in the guest's memory. A first `node -e` in a new VM then takes about 170 ms instead of 490, and a first `python3 -c` about 105 ms instead of 235. No process stays behind. The files count towards the memory of every VM of that image. An idle Node VM uses about 71 MiB instead of 18, and saves and templates of it take longer than those of an empty one. Use `boot="lean"` or `--lean` if most VMs stay idle or never run the interpreter.

VMs started from one cache share what the guest kernel chose at boot, such as its address layout, stack canaries and allocator secrets. Random number generators and the clock are reseeded in each VM. An attacker who learns kernel addresses in one VM therefore knows them in others of the same image. Use `boot="cold"` or `--cold` for a separate kernel startup, at about 80 ms.

`mitigations="off"` or `--no-mitigations` starts the guest kernel without its defences against speculative execution attacks. On the test host this shortened a small command by 15–20% and a five-command loop by 20–25%. It removes the barrier between an ordinary guest process and its guest kernel. The host kernel keeps its own defences. Use it when everything inside the VM belongs to one trust domain. The default is unchanged.

`restore="copy"` and `restore="shared"` choose how a fork gets its memory. Copying is faster for a small checkpoint with much work ahead. Sharing keeps unchanged pages common to all branches and suits many idle branches. `auto` copies up to 96 MiB at the start, or 20 MiB if the host is short of huge pages, and shares for reusable workers. A direct `vm.fork()` of a VM from [saved boot state](#cached-startup) copies up to 96 MiB in either case. A copied fork rewinds in place and keeps its memory. A larger fork starts shared. If it holds 96 MiB to 1 GiB, a [long command](design.md) can switch it to a copy, which then uses as much memory as the saved data. Above 256 MiB this needs eight times as much memory in free huge pages, so that many large forks go back to sharing. Choose `shared` to prevent copies when many forks run long commands on a host with little memory.

### Prepare a large fresh heap

Linux can [populate writable pages](https://man7.org/linux/man-pages/man2/madvise.2.html) and [prepare KVM translations](https://docs.kernel.org/virt/kvm/api.html#kvm-pre-fault-memory) before a guest starts a large allocation. For a fresh, unmarked VM with `info()["prefetch"]` enabled, call `vm.populate_memory(256, offset_mib=0, workers=4)` or `await vm.populateMemory(256, {offset_mib:0, workers:4})`. Offsets count RAM and skip the x86 device hole. `populated_kib` includes existing pages and `prefetched_kib` counts translations completed by KVM. A later guest free-page report can release unused memory. Reserve enough host RAM for the entire range. A failed operation may have already populated part of the range.

If the range is unknown, the VMM [finds it by itself](design.md) while a command runs and prepares up to 32 MiB at a time. This is on by default for Linux agents where KVM can prepare translations, also in restored VMs and forks. It is off under a `limits` memory limit below the guest's RAM, because pages prepared for nothing could reach that limit, and while a savepoint is active or a balloon target is set. `ram_readahead=False` or `ramReadahead:false` turns it off. `True` ignores the limit, and raises an error where the feature is impossible. `info()["ram_readahead"]` shows the state, and `readahead_scans`, `readahead_us` and `readahead_kib` count the work. Restored VMs and forks also map their saved memory in bulk during longer commands, and these counters include that. `prefetch=False` turns both off.

### Resume a write-heavy build

On Linux, `vm.prepare_writes(max_mib=8192, workers=8)` proactively makes private copies of backed RAM on a restored VM or template branch. Use it when many vCPUs will immediately write to a large existing working set. JavaScript uses `await vm.prepareWrites(8192, {workers: 8})`. Python's asynchronous client has the same method as the synchronous one. Check `vm.info()["prefetch"]` first. The operation needs KVM pre-fault support and a running, unpaused controller. It executes no guest instructions and consumes no pending process output.

```python
from bloodbox import Box

with Box() as source, source.popen("cat") as job:
    with source.template(storage="file") as seed, seed.branch() as vm:
        if vm.info()["prefetch"]:
            report = vm.prepare_writes(64, workers=2)
            print(report["private_kib"], report["skipped_kib"])
        pipe = vm.attach_process(job.id)
        assert pipe.communicate(b"resume").stdout == b"resume"
```

The explicit budget is 1–65,536 MiB. It limits the sum of inspected backed ranges, including existing private copies and skipped pages. Process memory can be higher. A dense copy also uses up to 128 MiB of temporary address space and can bring the original file into cache. Repeating a call starts at the same end of the RAM map. `private_kib` counts prepared bytes in KiB. `prefetched_kib` counts bytes accepted by KVM in KiB. The two counts may differ.

`prepare_writes` defaults to `resident_only=True`. Pages absent from the host cache during the check count toward `skipped_kib`. Their contents remain available through ordinary page faults. The [Linux residency check](https://man7.org/linux/man-pages/man2/mincore.2.html) is a point-in-time observation. Pages can be evicted during the operation. Use `resident_only=False` to include cold data when you plan to overwrite most of the heap and can afford the storage reads. For compatibility, `prefetch_memory` defaults to including cold data and accepts the same option.

The VMM copies the current contents, including guest writes since restore. It skips unbacked spans. When the next mark, rewind or checkpoint needs the dirty log, the VMM compares newly flagged pages in prepared ranges against the base. This avoids copying an unchanged heap into the next snapshot. An earlier savepoint and reported free pages still count where needed to restore the previous bytes. The comparison can be expensive on a large heap. Use ordinary demand paging for sparse work, high fan-out, or a tight memory budget. Time the entire operation through useful guest output.

## Data volumes and raw disks

```python
from uuid import uuid4
from bloodbox import Box, Volume

disk = Volume.create("data-" + uuid4().hex, size_mib=128)
copy = "copy-" + uuid4().hex
try:
    with Box(volume=disk, memory=128) as writer:
        writer.checked("exec", cmd="printf shared >/data/note")
        writer.save_volume(copy)
    try:
        with Box("ubuntu", volume=copy, memory=128) as reader:
            assert reader.exec("cat /data/note")["stdout"] == "shared"
    finally:
        Volume(copy).delete()
finally:
    disk.delete()
```

Build `make storage` first. `Volume.create` creates a blank ext4 filesystem. A guest receives a private copy at `/data`. `save_volume` synchronizes and freezes ext4 for capture, publishes a new immutable volume, then thaws the guest. For database consistency, use a database checkpoint or shut down the writer before a disk-only handoff. A VM snapshot can preserve live processes and unflushed buffers together.

`Volume.import_raw(name, path)` and `Volume(name).export_raw(path)` copy opaque disk bytes without mounting them on the host. A drive can be 32–131,072 MiB in whole MiB. `System(root, drives=[a, b, c])` exposes up to four independently writable disks, even if names repeat. `save_disk(name, index=0)` exports a private disk. The root is `vda` at index 0. Extra drives are `vdb` through `vdd` at indices 1–3. Sync, quiesce or power down the guest before export.

- `disk_mode="auto"` uses an unlinked working file for named disks and prefers private mappings for sealed branches.
- `disk_mode="memory"` preserves the source and stores private changed pages in memory. It requires the host's page tracking support. Large modifications increase resident memory.
- `disk_mode="file"` uses an unlinked working file and tries filesystem reflinks before sparse copying. Use `seed.branch(copy_disk=True)` for the corresponding sealed-template option.

### Whole-system devices and services

`System` checkpoints preserve the command line, terminal choice, raw or service port, pending descriptors and read offsets. A [live pipe](machines.md#unprivileged-system-tools) belongs to its guest. After forking, call `child.attach_process(proc.id)` on the new machine. Already delivered input and output belong to the controller. Checkpoint the application cursor or resume a message at its known offset. A rewind cannot undo an edit or message already sent outside the VM.

Call `vm.wait_agent()` **before** capturing a service template. A connected service enables `seed.rollouts`, shell-command lease probes and warmups. These run as the guest's service user. The Python and asyncio interfaces are identical to the compact agent. Rollout change export requires an immutable workspace overlay and is unavailable for full disks. For a plain console system, use a trusted callback probe. Warmup changes persist in a single-use lease. Rollout warmups are rewound.

Use `vm.wait_agent()` after an actual power cycle. Process handles and interpreter state die with the old kernel. A saved disk also needs a fresh boot. Use a live checkpoint to resume an open transaction. The [system workload](../bench/system_tools.py) verifies both paths and checks that a committed SQLite transaction survives a forced power cycle following `sync`. For clean offline export use a guest shutdown and check the halt reason first.

## Reclaim idle memory

`vm.trim()` returns eligible pages to the host. Compact guests report free ranges. Other profiles can release zero-filled private pages. A live mark restricts reclamation. `make density` prepares a verified local kernel text cache. `vm.trim(share_kernel=True)` can share unchanged code on a fresh compact single-vCPU guest without a volume, link, engine, direct root or live mark.

The distribution kernel and whole systems can negotiate a Virtio balloon. `vm.balloon(48, wait_ms=15000)` asks the agent guest to **withhold** 48 MiB. A target of zero returns memory. A whole system uses a nonblocking request, then `console` or `keep_running` to progress the driver. Inspect `info()["balloon"]` for the target and actual counts in 4 KiB pages. The guest may decline or deflate under pressure. A timeout leaves the request outstanding.

Free-page reporting is independent of explicit balloon requests. The default enables reports on compatible fresh VMs up to 8 GiB. Beyond this size, a cold fork can spend a long time walking kernel page metadata with interrupts disabled. Pass `page_reporting=True` or `False` to override the fresh boot policy. A restored VM retains the device configuration captured in its snapshot. The cumulative reported and advised page counts can include the same page more than once. Measure actual host memory separately.
