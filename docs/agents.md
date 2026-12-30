# Agent API

[← Bloodbox](../README.md) · [SDKs](#clients) · [Protocol](#requests-and-errors) · [Commands](#run-commands) · [Files](#inspect-and-edit-a-workspace) · [Metrics](#observe-a-vm-without-advancing-it) · [Processes](#live-processes) · [MCP](#model-context-protocol)

Start a controller once for each working session. A VM serializes foreground requests, which makes the next command's view of files, processes and input streams predictable. To run work concurrently, choose independent branches or guest jobs. To reduce round trips, group small calls. Use [whole-machine rollback](checkpoints.md) when a failed test could leave a database or interpreter in the wrong state.

## Clients

| Interface | Entry | Best fit |
| --- | --- | --- |
| Python | `from bloodbox import Box, System` | Full local API including sealed templates, rollouts, change export, live language servers and Docker helpers |
| Python asyncio | `from bloodbox import AsyncBox, AsyncSystem` | Task-aware serialization, bounded fan-out, async process and TCP streams |
| Node and Bun | [ES module](../sdk/bloodbox.mjs) and [TypeScript declarations](../sdk/bloodbox.d.mts) | Promise-based controllers over JSON Lines or shared memory, including cancellation, templates, PTYs, processes, streams and serial guests |
| JSON Lines | `./bloodbox serve IMAGE [SNAPSHOT]` | Trusted local clients that manage VM lifetime |
| Model Context Protocol | `./bloodbox mcp IMAGE [SNAPSHOT]` | A model's tools in one guest, or in a limited number of copies, with no host lifecycle namespace |

For a guest booted from a writable root disk, provision [the system service](machines.md#unprivileged-system-tools), choose `System(..., port="agent")` and call `wait_agent()`. The service runs file and process tools in `/workspace` as `bb-agent`. Use `agent_shell()` for its persistent shell. `System.shell()` remains a separate operator console. Command timeouts terminate the command's cgroup, leaving init and unrelated services running. JavaScript uses `waitAgent()` and `agentShell()`.

These examples target Linux. Python uses shared memory automatically when the local transport is available and can fall back to stdio. Force `transport="pipe"` for JSON Lines or `transport="shared"` to require the native channel. Both transports use the same tool semantics. Python supports sealed templates and bulk artifacts through a private descriptor channel. Node and Bun support [private templates](checkpoints.md#templates-in-node-and-bun) with an optional Node-API module. Keep these capabilities in the trusted controller.

```python
from bloodbox import Box

with Box() as vm:
    vm.write_many({"operand": "12", "factor": "7"})
    assert vm.read_many(["operand", "factor"]) == {"operand": "12", "factor": "7"}
    result = vm.exec(["sh", "-c", 'printf "%s" "$GREETING" && cat'],
                     env={"GREETING": "hello "}, stdin="guest")
    assert result["ok"] and result["stdout"] == "hello guest"
    assert vm.exec_bytes(["cat"], stdin=b"\x00\xff")["stdout"] == b"\x00\xff"
```

```python
import asyncio
from bloodbox import AsyncBox

async def main():
    async with AsyncBox() as vm:
        await vm.write("token", "base")
        async with await vm.template() as seed:
            async def evaluate(child, label):
                await child.write("token", label)
                return await child.read("token")
            assert await seed.map(["a", "b"], evaluate, concurrency=2) == ["a", "b"]
        assert await vm.read("token") == "base"

asyncio.run(main())
```

```js
import { strict as assert } from "node:assert"
import { Box } from "./sdk/bloodbox.mjs"

const vm = await Box.open("alpine")
try {
  await vm.write("greeting", "hello")
  const results = await vm.execMany(["cat greeting", ["printf", "done"]])
  assert.equal(results.results[0].stdout, "hello")
  assert.equal(results.results[1].stdout, "done")
  const data = Buffer.from([0, 255, 13, 10])
  const copied = await vm.execBytes(["cat"], {stdin:data})
  assert.deepEqual(copied.stdout, data)
} finally {
  await vm.close()
}
```

Python context managers close the controller even after exceptions. JavaScript also supports `Symbol.asyncDispose`. Cancelling an asyncio request before it owns the VM leaves the active request alone. Cancelling an in-flight call or aborting a JavaScript controller can terminate that VM and reject queued work. Use a normal `timeout_ms` for a recoverable command deadline. If the transport closes mid-command, the result is unknown. Do not retry a side effect until its state is known.

### JavaScript transport

The default `transport:"pipe"` works with Node and Bun alone. For Linux KVM, build `make node-templates` and open a VM with `await Box.open("alpine", {transport:"shared"})`. Check `vm.transport`. The client and the VMM exchange requests through one private mapping. The guest cannot map it. Each response is copied before the next request can reuse that memory.

`execBytes` returns `Uint8Array` streams and accepts text or bytes as `stdin`. On shared memory the SDK sends raw bytes for binary file operations, `execBytes`, live pipes, TCP streams and the secondary Virtio port. Pipe mode uses base64 internally. `exec` still returns strings. For independent calls, `batch` can fit up to 128 requests in one shared frame. A larger batch is split automatically. If replies exceed the mapping, the SDK consumes a complete prefix and requests the remainder. Use `runSteps` to run a group inside the guest.

The client parks on long calls. `spinUs` optionally polls for up to 128 µs on small, usually fast operations. Polling occupies the JavaScript thread during that interval. It defaults to zero. `burstUs` is a separate guest setting. For an interactive file loop, try `await Box.open("alpine", {transport:"shared", spinUs:128, burstUs:64})`. Use the [JavaScript benchmark](../bench/js_channel.mjs) to check CPU use and tail latency under your concurrency and host load.

### Short file operations

For a tight loop of `read`, `write` and `ping` calls, try `Box("alpine", transport="shared", burst_us=64)`. The same option works in `AsyncBox`. It keeps a Linux vCPU available for the next eligible call for a bounded interval after a reply. Zero, the default, parks the VM immediately. A setting from 1 to 128 microseconds can reduce repeated handoffs but costs host CPU while waiting. Set it on the basis of your actual spacing between calls. A model thinking for several seconds gains nothing from spinning after every request.

Use the built-in Linux kernel with one vCPU, no attached volume, no private link and no Docker engine. Check `vm.info()["burst_us"]` for the active setting. Other operations wait for the worker to stop before accessing guest state. Template branches inherit the interval. Training disables it. Compare latency through the final reply, CPU per call and time through the next barrier with `python3 bench/bursts.py`. `python3 bench/burst_stress.py` checks the handoff around idle gaps, forks, pauses and rewinds.

### Install the clients

The kernel, guest and images stay in the checkout, so install from there after `make`.

```text
pip install -e /path/to/bloodbox      # Python module and the bloodbox command
npm install /path/to/bloodbox         # import { Box } from "bloodbox"
```

Neither package is published or works without the checkout.

## Requests and errors

A JSON Lines session takes one UTF-8 object with an `op` field per line, up to 1 MiB per request. It returns one JSON object per request in order. Python `vm.call(op, **fields)` and JavaScript `vm.call(op, fields)` send ordinary requests. `checked` raises a `ToolError` with the operation and full result when `ok` is false. Use `exec` or `call` when nonzero results are normal. File helpers such as `read` and `write` check their results.

```sh
./bloodbox serve alpine <<'JSON'
{"op":"exec","argv":["printf","%s","ready"]}
{"op":"exec","cmd":"echo diagnostic >&2 && exit 7","limit":1024,"capture":"tail"}
{"op":"write","path":"note","data":"hello"}
{"op":"read","path":"note","offset":1,"limit":3}
{"op":"search","query":"hello","glob":"*"}
JSON
```

| Result | Interpretation |
| --- | --- |
| `ok`, `code` | Success and exit status. A failed operation may also carry `error`. For streams, distinguish transfer success from child exit. |
| `stdout`, `stderr` | Separate text streams. Invalid UTF-8 is replaced in text mode. Use bytes or base64 for opaque data. |
| `stdout_bytes`, `stderr_bytes` | Guest byte counts before text conversion and cropping |
| `stdout_truncated`, `stderr_truncated` | Output was clipped. A split position can identify the retained head and tail. |
| `timed_out` | A guest deadline expired. Recovery from a stopped VMM requires a fresh VM or checkpoint. |
| `elapsed_us` | Controller dispatch duration. Client end-to-end time also includes framing, waiting and decoding. |

Ordinary requests default to 10,000 ms and 16,384 bytes per stream. Where supported, set `timeout_ms` from 1 to 120,000 and `limit` from 1 to 262,144. `capture` accepts `head`, `tail` or `head_tail`. Keep small limits for noisy tests, check the truncation flags, and save full logs as files when needed. JSON binary writes take `base64:true` and encoded `data`. Commands take `stdin_base64:true` for encoded input and `base64:true` for lossless output. Python `exec_bytes` and `tcp_bytes` avoid manual conversion.

## Run commands

On Apple silicon, rebuild the [native runtime and prepared snapshots](../macos/README.md) with `make setup`. Both Python and JavaScript support ordered `exec_many` groups, binary stdin and checks that roll back a failed group on a disposable disk. A persistent macOS disk requires `atomic=False`. Explicit marks, patches and atomic mixed batches require `checkpoints=True`. The native controller reports `exec_capture` in `info`. Use a fresh guest or new checkpoint for single-command `tail` and `head_tail`. Old checkpoints support `head` only. The SDK checks old controller support before sending a request for extended capture.

On macOS, groups can mix files and commands. You can also use resident shell, Python and JavaScript cells in individual calls, groups and trials. Rebuild the guest snapshots as well as the controller. Check `vm.info()["resident_cells"]` for the active Mac guest. On a Mac, use `make dev-images` to prepare Python and Node. Trials require `checkpoints=True`.

For repeated Python work on Linux, `make python-ready` builds `Box("python-ready")`. It includes checked bytecode for common imports. Use `vm.python` to keep one interpreter alive, `forked=True` to discard one evaluation's interpreter changes, or a trial to roll back the filesystem too. [Measure the first result and first error](testing.md#python-startup) on your own machine.

- `exec` accepts a shell script or an argument vector, optional `cwd` relative to the workspace, `env` and `stdin`. A shell script goes to a fresh `/bin/sh -c`. Prefer an argument vector when passing data. Direct argv avoids interpreting shell metacharacters. The packed command and environment must fit 65,535 bytes. Stdin is bounded to 256 KiB. Foreground descendants are cleaned up on completion.
- `shell(source)`, `python(source)` and `javascript(source)` reuse one resident interpreter per VM. Shell variables and directory changes, Python globals and JavaScript state persist. Include Python or Node in the image first. Explicitly print results. A timeout ends the interpreter. Use `cell_close()` before switching languages.
- `shell(source, forked=True)` and `python(source, forked=True)` run each call in a child of the resident interpreter. This keeps preloaded functions, imports and data available while discarding changes to the child's variables and working directory. Guest files, sockets and open file offsets remain shared. Use this within one trust domain. A subshell can still signal its parent and may report the parent's `$$`. The guest cleans up processes left by the child. Timeouts close the resident interpreter too. Python requires a single thread at the fork point and skips interpreter shutdown hooks in the child. A refused fork reports code 125. JavaScript has no disposable mode.
- `exec_many(commands)` runs 1–128 fresh commands in order with a shared deadline. Entries can be scripts, argv lists or dictionaries containing `cmd` or `argv` with `cwd`, `env` and `stdin`. The combined encoded guest input is limited to 256 KiB. Per-step stream space is `min(limit, 262144 // count - 40)`. The reply contains the attempted prefix in `results`. Execution stops at the first error by default. `stop_on_error=False` continues within the same deadline. A failed group rolls back by default. `dry_run=True` rolls back success too. `atomic=False` explicitly retains partial changes.
- `run_steps(steps)` combines file access, commands and interpreter cells in [one request to the guest](#combine-files-and-commands). A failure rolls back the machine by default.
- `batch(requests, atomic=False)` pipelines ordinary tools through the host controller. Each operation has its own budget. This supports a wider range of tools, attempts all supported requests and returns an ordered list. Set `atomic=True` to rewind the group on failure. Lifecycle requests are excluded.
- `parallel(commands, concurrency=4, first_slot=1)` starts independent jobs in waves. A wave has one elapsed-time budget, including setup. Choose up to eight free slots and at most 256 commands. Results preserve input order. Earlier waves can change the state seen by later waves. Use separate VMs if work must be isolated.
- `trial(command, language="exec")` returns captured output and rewinds the whole guest even after success. `rewind_us` reports the reset cost. See [templates and rollouts](checkpoints.md#prepare-many-independent-evaluations) for parallel scoring.

```python
from bloodbox import Box

with Box() as vm:
    vm.write("status", "clean")
    failed = vm.exec_many(["printf changed >status", "exit 7", "touch skipped"])
    assert failed["rolled_back"] and len(failed["results"]) == 2
    assert vm.read("status") == "clean"
    assert vm.shell("x=41")["ok"]
    r = vm.shell('x=$((x+1)); echo "$x" > answer; exit 3', forked=True)
    assert r["running"] and r["code"] == 3
    assert vm.shell('echo "$x"')["stdout"] == "41\n"
    assert vm.read("answer") == "42\n"
```

### One command from a terminal

`./bloodbox run [OPTIONS] IMAGE 'COMMAND'` streams output as it arrives and exits with the command's status. Use `IMAGE -- PROGRAM ARG...` to skip the shell. The VM ends when the command does, or when its reader goes away.

| Option | Effect |
| --- | --- |
| `--memory MIB`, `--cpus N` | Size of the guest |
| `--timeout SECONDS` | Stop with status 124. There is no limit by default |
| `--env NAME=VALUE`, `--cwd PATH`, `-i` | Variables, directory below `/workspace`, standard input |
| `--workspace NAME`, `--volume NAME`, `--kernel NAME` | [Packed project](machines.md#bring-a-project), data volume, kernel profile |
| `--patch FILE` | Write the changes in `/workspace` as a Git patch, whatever the exit status |
| `--save NAME` | Keep the VM as a [durable snapshot](checkpoints.md#durable-snapshots) after the command |
| `--allow HOST`, `--network-log FILE` | [Limited network access](network.md) |
| `--limit-cpus N`, `--limit-memory MIB` | [Host limits](#limit-host-resources) |
| `--no-mitigations`, `--cold`, `--lean` | [Launch and system call speed](checkpoints.md#cached-startup) |

An image's own variables, such as `PATH` and toolchain locations, apply to every command. Images imported by an earlier version need another `scripts/oci.sh` run for that.

### Limit host resources

`limits={"cpus": 0.5, "memory": 512}` in Python and JavaScript, or `--limit-cpus` and `--limit-memory`, put the VM process into a systemd user scope of its own. `cpus` counts host CPUs. `memory` counts MiB for the whole process, including guest RAM, and allows no swap. Leave about 32 MiB above the guest size. A VM that exceeds its memory limit is killed and other VMs continue. Forks get the same limits in separate scopes. Starting a scope adds roughly 50 ms to a launch. A network proxy runs outside the limit.

### Combine files and commands

Use `run_steps` when the inputs are known in advance. This example tests a change and previews its output. The failed final check restores both the file and a variable in a running shell.

```python
from bloodbox import Box

with Box("alpine") as vm:
    vm.write("price", "5")
    assert vm.shell("rate=2")["ok"]
    plan = [
        {"op": "write", "path": "price", "data": "7"},
        {"op": "shell", "source": "rate=3; echo $((rate * $(cat price))) >total"},
        {"op": "read", "path": "total"},
        {"op": "exec", "cmd": 'test "$(cat total)" -le 20'},
    ]
    r = vm.run_steps(plan, timeout_ms=2000)
    assert r["rolled_back"] and r["code"] == 1
    assert r["results"][2]["stdout"] == "21\n"
    assert vm.read("price") == "5"
    assert vm.shell('echo "$rate"')["stdout"] == "2\n"
```

The asyncio method is `await vm.run_steps(plan, ...)`. Node and Bun use `await vm.runSteps(plan, options)`. Each step is an object. `write` takes `path` and `data`, `read` takes `path` and an optional byte `offset`, and `exec` takes the same command fields as `exec_many`. The Python and JavaScript clients encode byte inputs automatically. Use `base64=True` on the group to preserve binary output. `shell`, `python` and `javascript` take `source`, with optional `forked` on shell and Python. `cell_close` ends the resident interpreter. A step cannot reference an earlier result or contain another group. Use the guest filesystem to pass data between steps.

One deadline of 1–120,000 ms covers all 1–128 steps. The Linux guest input budget is 256 KiB including an 8-byte group header, 20 bytes per step and encoded arguments. Each output stream gets at most `min(limit, 262144 // count - 40)` bytes. `stream_limit` reports this cap. `read` starts at the offset and reports truncation, independent of the command capture mode. `results` preserves the attempted steps in order. A nonzero status stops the group unless `stop_on_error=False`. Expiration always stops it. A validation error can arrive before any step runs.

`dry_run=True` returns the output and rewinds even after success. `atomic=False` skips the undo point and retains partial changes. The two options are mutually exclusive. Atomic groups preserve an outer mark. External effects such as output already observed by the controller cannot be undone. Atomic groups are unavailable on linked Linux guests.

## Inspect and edit a workspace

File tools work relative to `/workspace`. They reject absolute paths, traversal, symlink following and crossing mounts. A shell command still has the permissions of its guest user. Use `readlink` to inspect a link as data.

| Python call | Behavior |
| --- | --- |
| `read(path, offset=0, limit=262144, binary=False)` | One complete file or suffix. Raises on truncation. For paging, use `call("read", ...)` and inspect byte counts. |
| `read_many(paths)` | One guest call for up to 128 distinct paths, returning a dictionary. Refuses partial data. Shared output budget applies. |
| `write(path, data)` | Atomic file replacement using text or bytes. The parent must exist. Standard payload limit is 256 KiB. |
| `edit(path, old, new)` | Exactly one nonempty match in a text file. Ambiguity or a stale value fails. |
| `patch(edits, check="", dry_run=False)` | Up to 64 ordered `{path, old, data}` edits and an optional test command. Restore the entire guest on failure or dry run. |
| `apply(actions, atomic=True, check="", dry_run=False)` | Up to 128 actions within one 256 KiB guest frame, including paths, data and headers |
| `write_many(files, atomic=True)` | Group a path-to-data mapping using the same operation as `apply` |
| `put(path, data)`, `get(path)` | Linux bulk transfers with a default 64 MiB limit. Set `max_bytes` up to 1 GiB. Uploads stage then rename. |
| `open_artifact(path)`, `put_artifact(path, artifact)` | Forward a complete sealed file between VMs without copying it into Python. In JavaScript use `openArtifact` and pass the result to `put`. |

```python
from bloodbox import Box

with Box() as vm:
    reply = vm.apply([
        {"kind": "mkdir", "path": "src/lib", "parents": True},
        {"kind": "write", "path": "src/lib/run", "data": "#!/bin/sh\necho ok\n", "mode": 0o755},
        {"kind": "move", "path": "src/lib/run", "to": "src/check"},
        {"kind": "remove", "path": "src/lib"},
    ], check='test "$(src/check)" = ok')
    assert reply["ok"] and reply["patch"]["committed"]
```

`move` refuses an existing destination. `remove` handles a file, symlink or empty directory. `mode` controls the lower nine permission bits on a write. `patch.completed` counts finished actions. `failed_index` is zero-based when available. With `atomic=False` a filesystem error can leave earlier changes in place and the reply can report `partial`. Checks and dry runs require atomic mode.

`find("*.py", path="src")` and `search("TODO", glob="*.py", path="src")` return structured scans. Search is literal and returns the first match per line. Filters include `hidden`, `exclude`, `depth`, `offset`, `max_results` and a byte limit. `ignore_case` applies to search. Path traversal skips links and mounted filesystems. Line and column numbers are one-based byte positions. Snippets can be clipped. Each scan has work bounds, including 64 MiB of examined data, 100,000 entries, 64 levels and 512 results. Check `skipped`, `truncated` and `stopped`. Follow `next_offset` only on an unchanged tree. Files with NUL bytes or exceeding the text scan size can be skipped.

### Transfer a large artifact

The Linux agent moves bytes between a private memory file and the guest workspace. Both sides use bounded chunks. No guest path becomes a host path. Downloads count against host memory even when the SDK never reads the bytes. A guest modifying a file during download can produce an inconsistent result. Finish the writer or use a quiescent branch first.

```python
from bloodbox import Box

with Box("alpine", memory=192) as source, Box("ubuntu", memory=192) as target:
    source.put("payload", b"\x00\xff" * 500_000)
    with source.open_artifact("payload") as artifact:
        artifact.seek(10)
        target.put_artifact("input", artifact)
        assert artifact.tell() == 10
    assert target.get("input") == b"\x00\xff" * 500_000
```

Asyncio clients can use `with await source.open_artifact("payload") as artifact` and `await target.put_artifact("input", artifact)`. The object is a normal binary file. Close it once all consumers finish. Upload always starts at byte zero, independent of the current seek position.

Node and Bun use `make node-templates`. A sealed artifact survives VM exit and session rewind. `read({offset, length})` reads an exact slice. `for await (const chunk of artifact)` yields up to 1 MiB per iteration. Use `artifact.chunks({chunkSize})` for other sizes up to 16 MiB. All reads and uploads already submitted retain the underlying descriptor through completion. Closing the artifact prevents new operations.

```js
import { Box } from "./sdk/bloodbox.mjs"
import { strict as assert } from "node:assert"

const source = await Box.open("alpine", {memory:192})
let target, artifact
try {
  await source.put("payload", Buffer.alloc(1_000_000, 37))
  artifact = await source.openArtifact("payload")
  await source.close()
  target = await Box.open("ubuntu", {memory:192})
  const sent = await target.put("input", artifact)
  assert.equal(sent.size_bytes, artifact.size)
  assert.deepEqual(await target.get("input"), Buffer.alloc(1_000_000, 37))
} finally {
  artifact?.close()
  await target?.close()
  await source.close()
}
```

`put` takes a copy of caller-supplied bytes before returning control to JavaScript. Creating that input can briefly block the event loop for a large array. Passing an existing sealed artifact avoids that copy. The guest still receives its own file.

### Export a change

`vm.changes()` reports differences from the immutable workspace input. `original(path, binary=True)` and `readlink(path, original=True)` read original contents without following a link. `vm.export_changes()` returns a bounded `ChangeSet` with typed before and after values. `vm.diff()` renders a Git patch. It neither writes guest paths on the host nor applies the result.

```python
from bloodbox import Box

with Box() as vm:
    vm.write("example.txt", "hello\n")
    change = vm.export_changes()
    assert change.files[0].action == "added"
    assert "+hello" in change.diff()
    assert "-hello" in change.reverse().diff()
```

The default export excludes `.git`, limits content to 8 MiB and 4,096 files, and pauses running guest jobs and the interpreter during capture. Manually paused jobs stay paused. Docker writers are separate and must be quiesced by the controller. Export refuses incomplete scans. Use `object_format="sha256"` for a SHA-256 Git repository. The patch can represent binary blobs, symlinks, executable bits and missing final newlines. Git omits empty directories, ownership, timestamps and other mode bits. Review patches before use.

## Observe a VM without advancing it

On Linux, `metrics()` works on running and paused `Box` and `System` instances in Python, asyncio, JavaScript and JSONL (`{"op":"metrics"}`). It samples controller clocks and the [KVM binary statistics interface](https://docs.kernel.org/virt/kvm/api.html#kvm-get-stats-fd) on demand. Sampling never runs the guest or opens a device in it. The controller closes the statistics descriptors after each query.

```python
from bloodbox import Box

with Box("ubuntu") as vm:
    start = vm.metrics()
    vm.checked("exec", cmd="printf ready")
    end = vm.metrics()
    assert start["instance"] == end["instance"]
    cpu_us = end["cpu_us"] - start["cpu_us"]
    if "vcpu" in start and "vcpu" in end:
        exits = end["vcpu"]["exits"] - start["vcpu"]["exits"]
        assert exits > 0
```

- `elapsed_us` is monotonic time since controller initialization. `cpu_us` is process CPU time across the controller and all its threads, including vCPU execution. It can exceed wall time. Both include sampling overhead and exclude the SDK process.
- `instance` identifies this KVM instance within one controller. A new boot or named restore starts new KVM counters. In-place rewind preserves the counters. Take a new baseline after replacing the VM or opening a branch.
- `vcpu` sums cumulative events across vCPUs. The fields count VM exits, port I/O, MMIO, halt, external interrupts, injected interrupts, fixed page faults, TLB flushes, hypercalls and instruction emulation. Exit subclasses can overlap.
- `mmu` reports current mapping counts by page size and cumulative remote TLB flushes. Mapping counts can fall. Use process PSS and cgroup accounting to measure memory footprint. A host that lacks a complete set of counters omits the corresponding group.

## Live processes

Linux VMs normally run only during a call. `advance(milliseconds)` lets the guest progress without spawning another command. `with vm.keep_running(slice_ms=10)` runs the VM between foreground calls. Use this for a server that must respond to its peer while the controller waits elsewhere. On macOS, the VM already runs between calls. The same context manager checks its readiness and reserves the runner without creating a host thread. Ending the context leaves the native VM running.

### Jobs and pipes

On Apple silicon, `popen`, `processes` and `attach_process` work with the [native live process protocol](../macos/README.md). Use [background jobs](../macos/README.md#background-jobs) for programs that run between tool calls. Rebuild the guest with `make setup`, then rerun `make dev-images` and `make containers` for any optional profiles you need. Check `vm.info().get("process_slots", 0)` and `vm.info().get("background_jobs", False)` when restoring old checkpoints. Use `checkpoints=True` to save processes, including unread bytes. Job requests wait for exclusive use of the session. Close an open terminal before issuing them.

Eight slots are shared by jobs and interactive processes. Job slots are numbered 1–8. `start_job` defaults to slot 1. `popen` can select a free slot automatically. Completed workloads keep their slot until released. The Python and JavaScript clients report `ok: false` for a job that exits with a nonzero code. A stop request that kills a job and returns code 137 counts as a successful stop. For a container, release the container through its engine as well as closing the job running the Docker client.

- `with vm.start_job(cmd, slot=1) as job` retains independent rolling log tails of up to 65,536 bytes per stream. `poll` returns logs and status, `wait` waits for exit, `pause` and `resume` control the process tree, and `stop` releases its slot. `vm.jobs()` lists jobs. `vm.job(slot)` reattaches to a saved slot.
- `with vm.popen(cmd) as p` exposes input and two output pipes with backpressure. `p.io(data, wait_ms=25, limit=65536, shutdown=False)` returns bytes, the accepted prefix length, exit status, EOF flags and input state. Write only the remaining suffix in the next call. `readline=True` leaves the next stdout line in the guest and can return a prefix of up to 4,096 bytes.
- `p.communicate(data, timeout_ms=10000, max_bytes=8 << 20)` pumps both directions and closes stdin after delivery. A `ProcessLimit`, `ProcessTimeout` or `ProcessPaused` carries `accepted` and `partial`. Preserve already-read bytes when resuming. Use `interrupt`, `terminate`, `kill`, `pause`, `resume` and `close` to control the process. `processes()` lists handles. `attach_process(id)` does not launch a replacement.
- `term_open`, `term_io` and `term_close` manage one interactive guest PTY with resize, partial input and terminal output. Check `input_bytes` and `running`. A terminal can emit arbitrary control sequences.

On Apple silicon, terminals require a guest with PTY support. Check `vm.info()["pty"]` after opening or restoring a VM. A checkpoint retains the guest it captured. A live terminal permits checkpoint and terminal operations, status and pings. Close it or read through exit before starting more commands. Existing processes keep running in the meantime.

```python
from bloodbox import Box

with Box() as vm, vm.popen("printf 'first\\nsecond\\n' && cat") as p:
    assert p.io(readline=True, wait_ms=1000).stdout == b"first\n"
    with vm.fork() as child:
        for pipe, suffix in ((p, b"left"), (child.attach_process(p.id), b"right")):
            with pipe:
                result = pipe.communicate(suffix)
                assert result.done and result.stdout == b"second\n" + suffix
```

Attach handles to the VM whose state you intend to use. Checkpoints contain the guest's pending bytes. Bytes already returned to a caller are outside the checkpoint.

### Services and TCP

Linux and macOS support guest TCP. On Apple silicon run `make setup` again after upgrading the agent, and `make dev-images` for the language images. Check `vm.info()["loopback"]` on each Mac snapshot. An older guest can report `false` even when the controller understands the API. Use `popen` to run the server on either platform. The following example uses a Linux job.

`wait_port(port)` polls guest loopback. `tcp(port, data)`, `tcp_bytes` and `http(port, path)` make one bounded request to guest `127.0.0.1`. The HTTP helper handles a single response without host proxy settings, automatic credentials or remote network access. Python returns a response with `status`, `headers`, `body`, `text` and `json()`. Provision the Python image with `scripts/dev-images.sh --missing python` for this example.

```python
from bloodbox import Box

with Box("python", memory=256) as vm:
    vm.write("message", "hello")
    with vm.start_job(["python", "-m", "http.server", "8080", "--bind", "127.0.0.1"]):
        vm.wait_port(8080)
        response = vm.http(8080, "/message")
        assert response.status == 200 and response.body == b"hello"
```

For a persistent socket use `with vm.connect(port) as conn`. The guest owns the connection, with up to 16 handles. `io` combines partial writes and reads, `sendall` and `readexactly` handle common transfer loops, and `shutdown_write` half-closes. Check `Transfer.accepted`, `data`, `read_eof` and `write_closed`. A `StreamTimeout` reports `sent` and `partial`. After branching, use `child.connection(conn.id)`. `vm.connections()` shows active handles and counters. Protocol parsers must avoid reading ahead across a checkpoint.

### Language servers

A bounded Python client speaks the Language Server Protocol on the guest process's stdio. Build `make build/typescript.sqfs` first. The server and its project cache live inside the VM. Positions use zero-based lines and UTF-16 characters.

```python
from bloodbox import Box

with Box("typescript", memory=768) as vm:
    vm.write("index.ts", 'const answer: number = "wrong"\n')
    with vm.lsp(["tsc", "--lsp", "--stdio"]) as server:
        server.open_document("index.ts", "typescript")
        assert server.diagnostics("index.ts")["items"]
        with vm.fork() as branch:
            with branch.attach_lsp(server.id) as other:
                other.change_document("index.ts", "const answer: number = 42\n", version=2)
                assert not other.diagnostics("index.ts")["items"]
        assert server.diagnostics("index.ts")["items"]
```

Use `open_document`, `change_document` and `close_document` to manage the editor buffer. A buffer change does not write the file. The client exposes `hover`, `definition`, `references`, `completion`, `symbols`, `diagnostics`, `request`, `notify` and `wait_for`. Pull diagnostics require server support. `attach_lsp(id, cwd=...)` attaches to an initialized server with the same workspace-relative path. Host-side events and consumed stderr are outside snapshots. Initialization defaults to 30 seconds. Framing limits apply across messages, with an 8 MiB default budget. Unsupported workspace edits are declined. Malformed or partially timed-out exchanges can close that language server. `shutdown()` performs protocol shutdown and returns actual process status. `close()` tears down the guest process tree. See the [Go and TypeScript workload](../bench/language.py) for complete checks and shutdown results.

## Model Context Protocol

Run `/absolute/path/to/bloodbox mcp alpine` as a stdio subprocess, or add a trusted snapshot name. Configure an image and workspace before launching. The client owns process lifetime. The server speaks the [2025-11-25 MCP tools protocol](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). Use `tools/list` for the precise input schema. The [catalog](../host/mcp.blood) is also checked into the source tree.

### Choose what to expose

Tool schemas can consume [agent context](https://www.anthropic.com/engineering/code-execution-with-mcp) even when a task never uses them. Pass `--tools` after the image and any snapshot name. The server validates the complete list before boot. Repeated, empty, unsupported and unknown names are errors. Each call checks the same selection used for discovery. A mark or rewind cannot expand it.

| Operator's task | Example command |
| --- | --- |
| Inspect files in a prepared guest | `./bloodbox mcp alpine prepared --tools read,read_many,find,search` |
| Preview file changes and run checks together | `./bloodbox mcp alpine --tools run_steps,write,read,exec` |
| Run edits and checks on an Alpine VM | `./bloodbox mcp alpine --tools read,write,read_many,exec,exec_many,search,patch,trial` |
| Offer a systemd guest's service | `./bloodbox system mcp ubuntu-root --cpus 2 --console hvc0 --tools read,write,exec,mark,rewind,unmark` |

The model must have access to `run_steps` and every individual tool used by the group. Blood checks the whole list before sending anything to the guest. The MCP version accepts text and always takes a rollback point. A disabled subtool or an unsupported option rejects the entire request.

This is a tool allowlist. It does not constrain what an exposed tool can do inside the VM. For example, `exec`, interpreters, jobs, `trial` and the `check` option of `apply` or `patch` can run arbitrary guest commands. Omit them from file-inspection sessions. A readable file can contain secrets. Configure the client to review consequential actions.

Full-system MCP requires a [provisioned guest service](machines.md#unprivileged-system-tools). The first valid tool request waits for the greeting, by default for up to 180 seconds. Set `--boot-timeout-ms` from 1 to 600000. Discovery and protocol pings can complete before the OS starts its tools. If startup fails, restart the session after checking the image and seed. The server does not retry commands. Only the operator can select a boot disk, give the guest more drives or choose a saved snapshot at startup. The full-system catalog omits `changes` and `original`. Its `shell` tool uses the unprivileged interpreter. The model never gets console access through this interface.

### Let the model fork its VM

`./bloodbox mcp --forks 4 alpine` adds four tools and a `vm` argument on every other tool. The model can copy its VM with all files, memory and processes, try a different fix in each copy and continue with the best one. Launcher options come before the image.

| Tool | Effect |
| --- | --- |
| `fork` | Copy a VM, or make `count` copies at once. Returns their numbers |
| `forks` | List the VMs in use and the limit |
| `adopt_fork` | Make a copy the main VM and discard the previous one |
| `close_fork` | Discard a copy |

The number after `--forks` is the most copies that can exist at once, up to 64. Calls to different VMs run at the same time and calls to one VM run in order. Tool selection, network rules and host limits apply to every copy. Copies use host memory for what they change, so choose the limit accordingly.

### Get the edits back

`./bloodbox mcp --patch FILE IMAGE` writes the main VM's workspace changes as a Git patch when the session ends, also after a disconnect or SIGTERM. `FILE` must not exist yet. Review the patch before applying it. A client that kills the server outright leaves no patch.

### Cancel a call

The server answers pings during a call and accepts `notifications/cancelled`. The guest then ends that command's process tree and the VM stays usable. This works in the ordinary guest. With a distribution kernel or a full-system guest, a cancelled command runs on until its timeout.

### Use the protocol

Try a speculative edit over stdio. The trial reads its own change. The final read returns `base` after the automatic rewind. In a long-lived client, wait for initialization to complete before sending the initialized notification and match each response by ID.

```sh
./bloodbox mcp alpine <<'JSON'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"write","arguments":{"path":"value","data":"base"}}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"trial","arguments":{"cmd":"printf candidate >value && cat value"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read","arguments":{"path":"value"}}}
JSON
```

| Purpose | Tools |
| --- | --- |
| Execute | `exec`, `exec_many`, `run_steps`, `trial`, `shell`, `python`, `javascript`, `cell_close` |
| Inspect | `read`, `original`, `read_many`, `find`, `changes`, `search` |
| Modify | `write`, `apply`, `patch`, `edit` |
| Local undo | `mark`, `rewind`, `unmark`, `savepoint`, `rollback`, `release` |
| Services | `jobs`, `job_start`, `job_poll`, `job_pause`, `job_resume`, `job_stop`, `wait_port` |
| Pipes | `process_start`, `processes`, `process_io`, `process_signal`, `process_close` |
| Guest loopback | `connect`, `connections`, `stream`, `disconnect`, `tcp` |

Tool replies omit common empty fields to reduce context cost. MCP uses text payloads and validates allowed keys. Models can rewind their own mark and create [nested savepoints](checkpoints.md#nested-savepoints). Offer all three savepoint tools together. Pass the integer `ticket` returned by `savepoint` to either `rollback` or `release`, newest first. The operator controls image selection, host files, the number of forks, snapshot names and deletion. An agent with shell access can still read and change anything its guest identity permits. Keep secrets and privileged guest sockets outside model-facing sessions.
