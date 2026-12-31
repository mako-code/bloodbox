# Python API reference

<!-- toc -->
- [Virtual machines](#virtual-machines)
  - [Box](#box)
  - [System](#system)
  - [Serial](#serial)
  - [ToolError](#toolerror)
- [Undo and copies](#undo-and-copies)
  - [Attempt](#attempt)
  - [Template](#template)
  - [Rollouts](#rollouts)
  - [Outcome](#outcome)
  - [Sessions](#sessions)
  - [Pool](#pool)
  - [Snapshot](#snapshot)
- [Processes and connections](#processes-and-connections)
  - [Job](#job)
  - [Process](#process)
  - [ProcessChunk](#processchunk)
  - [Connection](#connection)
  - [Transfer](#transfer)
  - [Response](#response)
  - [LanguageServer](#languageserver)
- [Files and disks](#files-and-disks)
  - [ChangeSet](#changeset)
  - [FileChange](#filechange)
  - [Volume](#volume)
- [Groups and containers](#groups-and-containers)
  - [Link](#link)
  - [Cluster](#cluster)
  - [ClusterTemplate](#clustertemplate-1)
  - [ClusterSnapshot](#clustersnapshot-1)
  - [Containers](#containers)
  - [Container](#container)
<!-- /toc -->

Every public class and method, generated from the source. The [guides](README.md) explain how to
use them together. All names are in the module `bloodbox`, or are returned by its methods.

`AsyncBox`, `AsyncSystem` and the objects they return have the same methods, which you `await`.
See [Python with asyncio](asyncio.md).

## Virtual machines

### Box

One persistent microVM. Use separate Box instances for parallel work.

```python
Box(image='alpine', *, memory=None, snapshot=None, workspace=None, cpus=1, disk=None,
    docker=False, volume=None, transport='auto', checkpoints=None, prefetch=True,
    page_policy='auto', kernel=None, sparse_ram=None, link=None, observe=True, disk_mode='auto',
    clock=None, page_reporting=None, burst_us=0, seedable=False, ram_readahead=None,
    restore='auto', boot='auto', mitigations='auto', allow_hosts=None, limits=None,
    remember=False)
```

[call](#boxcall) · [batch](#boxbatch) · [checked](#boxchecked) · [exec](#boxexec) · [exec_many](#boxexec_many) · [run_steps](#boxrun_steps) · [exec_bytes](#boxexec_bytes) · [trial](#boxtrial) · [job](#boxjob) · [jobs](#boxjobs) · [popen](#boxpopen) · [processes](#boxprocesses) · [attach_process](#boxattach_process) · [lsp](#boxlsp) · [attach_lsp](#boxattach_lsp) · [start_job](#boxstart_job) · [parallel](#boxparallel) · [advance](#boxadvance) · [balloon](#boxballoon) · [keep_running](#boxkeep_running) · [wait_port](#boxwait_port) · [tcp](#boxtcp) · [tcp_bytes](#boxtcp_bytes) · [connect](#boxconnect) · [connection](#boxconnection) · [connections](#boxconnections) · [http](#boxhttp) · [python](#boxpython) · [javascript](#boxjavascript) · [shell](#boxshell) · [cell_close](#boxcell_close) · [term_open](#boxterm_open) · [term_io](#boxterm_io) · [term_close](#boxterm_close) · [write](#boxwrite) · [apply](#boxapply) · [write_many](#boxwrite_many) · [read](#boxread) · [original](#boxoriginal) · [readlink](#boxreadlink) · [read_many](#boxread_many) · [edit](#boxedit) · [patch](#boxpatch) · [find](#boxfind) · [changes](#boxchanges) · [export_changes](#boxexport_changes) · [diff](#boxdiff) · [search](#boxsearch) · [containers](#boxcontainers) · [snapshot](#boxsnapshot) · [begin_snapshot](#boxbegin_snapshot) · [save_volume](#boxsave_volume) · [restore](#boxrestore) · [info](#boxinfo) · [metrics](#boxmetrics) · [pause](#boxpause) · [resume](#boxresume) · [park](#boxpark) · [boot](#boxboot) · [stop](#boxstop) · [delete](#boxdelete) · [snapshots](#boxsnapshots) · [mark](#boxmark) · [rewind](#boxrewind) · [unmark](#boxunmark) · [create_savepoint](#boxcreate_savepoint) · [rollback](#boxrollback) · [release](#boxrelease) · [savepoint](#boxsavepoint) · [attempt](#boxattempt) · [populate_memory](#boxpopulate_memory) · [prefetch_memory](#boxprefetch_memory) · [prepare_writes](#boxprepare_writes) · [trim](#boxtrim) · [put](#boxput) · [open_artifact](#boxopen_artifact) · [put_artifact](#boxput_artifact) · [get](#boxget) · [template](#boxtemplate) · [network_log](#boxnetwork_log) · [seal_template](#boxseal_template) · [fork](#boxfork) · [closed](#boxclosed) · [close](#boxclose)

#### Box.call

```python
call(op, **args)
```

Return a structured result. Guest errors are values, transport errors raise.

#### Box.batch

```python
batch(requests, *, atomic=False)
```

Pipeline workspace calls in order. With `atomic=True` undo all on any error.

All calls are attempted. Externally observed output cannot be rolled back.
For errors that stop the VM, recovery requires an earlier checkpoint.

#### Box.checked

```python
checked(op, **args)
```

Send one request like `call()`, and raise ToolError if it fails.

#### Box.exec

```python
exec(cmd=None, *, stdin=None, **options)
```

A shell string or direct argv. Pass cwd relative to the workspace.

In a VM opened with `remember=True`, the option `remember=True` loads the
saved result of a slow command that already ran after the same history.

#### Box.exec_many

```python
exec_many(commands, *, stop_on_error=True, atomic=True, dry_run=False, timeout_ms=10000,
    limit=16384, capture='head', base64=False)
```

One ordered group with fresh processes and one elapsed-time budget.

Accept 1-128 shell strings, argv lists or dicts with cmd/argv, cwd,
env and stdin. The returned results cover the attempted prefix only.
A failed command rolls back the full guest by default. `dry_run` always
rolls back. Each stream gets min(limit, 262144 // count - 40) bytes.

#### Box.run_steps

```python
run_steps(steps, *, stop_on_error=True, atomic=True, dry_run=False, timeout_ms=10000,
    limit=16384, capture='head', base64=False)
```

One ordered guest request for files, fresh commands and interpreter cells.

Specify op on each step. Input bytes are encoded automatically. The
top-level base64 option encodes every output. Files read from offset,
command streams use capture. Rollback includes resident processes.

#### Box.exec_bytes

```python
exec_bytes(cmd, *, stdin=b'', cwd='', env=None, limit=262144, timeout_ms=10000, capture='head')
```

Like exec, with byte streams in both directions and a 256 KiB default limit.

#### Box.trial

```python
trial(command, *, language='exec', **options)
```

Run one command, cell or steps group and roll back the guest, even on failure.

#### Box.job

```python
job(slot=1)
```

Reference a service slot, including one in a restored VM.

#### Box.jobs

```python
jobs()
```

List reserved job slots, including completed jobs with retained logs.

#### Box.popen

```python
popen(command, *, cwd='', env=None, slot=0)
```

Run a guest command with live pipes. Use as a context manager to release its slot.

#### Box.processes

```python
processes()
```

Return open pipe handles and the byte counts delivered through each one.

#### Box.attach_process

```python
attach_process(process)
```

Address an existing pipe handle, including one in a restored VM.

#### Box.lsp

```python
lsp(command, **options)
```

Start and initialize a language server over guest-only process pipes.

#### Box.attach_lsp

```python
attach_lsp(process, *, cwd='', **options)
```

Address an already initialized server after restoring a VM.

#### Box.start_job

```python
start_job(cmd, *, slot=1, stdin=None, **options)
```

Launch a guest process tree. Use the handle as a context manager for cleanup.

#### Box.parallel

```python
parallel(commands, **options)
```

Run up to eight guest jobs together in waves. Each result gets its own log tail.

#### Box.advance

```python
advance(milliseconds)
```

Let processes run for a bounded guest interval without spawning a command.

#### Box.balloon

```python
balloon(target_mib, *, wait_ms=0)
```

Ask the guest to give up this much of its configured RAM, or zero to return it.

A nonzero wait advances an agent guest until the driver reports the
requested size. A timeout leaves the request in force. Whole-system
guests use `console()` or `keep_running()` to advance without losing output.
Sizes and counters from the driver are in 4 KiB pages.

#### Box.keep_running

```python
keep_running(*, slice_ms=10)
```

Run jobs between calls. Native macOS VMs already run continuously.

#### Box.wait_port

```python
wait_port(port, *, timeout_ms=5000)
```

Wait for a TCP listener on 127.0.0.1 inside this VM.

#### Box.tcp

```python
tcp(port, data=b'', **options)
```

Send a bounded request to an in-guest listener, half-close, and read to EOF.

#### Box.tcp_bytes

```python
tcp_bytes(port, data=b'', *, timeout_ms=10000, limit=262144)
```

A single guest TCP exchange with binary input and output.

#### Box.connect

```python
connect(port, *, timeout_ms=5000)
```

A resumable connection to TCP 127.0.0.1 inside this guest.

#### Box.connection

```python
connection(connection)
```

Reference a stream by ID, including one inherited by a branch.

#### Box.connections

```python
connections()
```

List open streams and their guest byte counters.

#### Box.http

```python
http(port, path='/', **options)
```

Send one HTTP/1.1 request over the guest's loopback interface.

#### Box.python

```python
python(source, **options)
```

Evaluate a Python cell. `forked=True` copies the single-threaded interpreter.

The child inherits imports and variables. Guest files and open file
descriptions remain shared. Use `trial()` for a whole-VM rollback.

#### Box.javascript

```python
javascript(source, **options)
```

Evaluate a Node.js cell and await its returned promise inside the VM.

#### Box.shell

```python
shell(source, **options)
```

Source a script in a resident /bin/sh, or use `forked=True` for a subshell.

The subshell inherits variables and cwd. File changes persist.

#### Box.cell_close

```python
cell_close()
```

End the resident interpreter and its descendants. Preserve files.

#### Box.term_open

```python
term_open(cmd=('/bin/sh', '-i'), *, stdin=None, **options)
```

Start the single interactive PTY. Poll while running is true.

#### Box.term_io

```python
term_io(data=None, **options)
```

Send bytes, resize or drain the PTY. Check `input_bytes` before resending.

#### Box.term_close

```python
term_close()
```

Discard unread output and end all guest processes in the terminal.

#### Box.write

```python
write(path, data)
```

Replace a file with text or bytes. The directory must exist.

#### Box.apply

```python
apply(actions, *, atomic=True, check='', dry_run=False, timeout_ms=10000, limit=16384,
    capture='head')
```

Change up to 128 paths in order. A check or dry run requires whole-VM rollback.

Returns the result even on failure. With `atomic=False`, completed actions stand.
Actions are write(path, data, mode?), mkdir(path, parents?), `move(path, to)`
and `remove(path)`. Writes accept bytes or text. Modes are integers up to 0o777.

#### Box.write_many

```python
write_many(files, *, atomic=True)
```

One guest call for a mapping of relative paths to text or bytes.

#### Box.read

```python
read(path, *, offset=0, limit=262144, binary=False)
```

Read a file from offset to its end. Raise ToolError instead of returning a part of it.

#### Box.original

```python
original(path, *, offset=0, limit=262144, binary=False)
```

Read a regular file from the immutable workspace input.

#### Box.readlink

```python
readlink(path, *, original=False, binary=False)
```

Inspect a workspace symlink as data. Never follows the link.

#### Box.read_many

```python
read_many(paths, *, limit=16384, binary=False)
```

One guest round trip for up to 128 files. Refuse partial data.

#### Box.edit

```python
edit(path, old, new)
```

Replace old with new in a text file. The old text must occur exactly once.

#### Box.patch

```python
patch(edits, *, check='', dry_run=False, timeout_ms=10000, limit=16384, capture='head')
```

Apply ordered {path, old, data} replacements, undoing the VM if any check fails.

#### Box.find

```python
find(glob='*', *, path='', **options)
```

One bounded page of workspace entries. Globs match basenames.

#### Box.changes

```python
changes(glob='*', **options)
```

One page of changed paths relative to the original input, including dotfiles.

#### Box.export_changes

```python
export_changes(*, glob='*', exclude='.git', max_bytes=8388608, max_files=4096, quiesce=True)
```

Read a bounded change set. Temporarily pause jobs and the interpreter by default.

Docker containers live outside these groups. Stop container writers separately.

#### Box.diff

```python
diff(*, context=3, object_format='sha1', **options)
```

Return a Git patch as data. Never writes to or runs tools in the host project.

#### Box.search

```python
search(query, *, path='', glob='*', **options)
```

One hit per matching line, with 1-based byte columns and clipped text.

#### Box.containers

```python
containers
```

Control the explicitly enabled guest Docker daemon.

#### Box.snapshot

```python
snapshot(name, *, warmup=None, warmup_op='exec', precise=True, timeout_ms=10000, durable=True,
    incremental=True, track_changes=False)
```

Save a standalone VM checkpoint. Incremental RAM reuse is automatic on Linux.

A shell or resident cell warmup runs in a discarded copy. Incremental
checkpoints may inherit that list of pages without replaying the
warmup. With `incremental=False`, write fresh RAM extents and drop
inherited page hints even on reflink filesystems.
For frequent saves of a large fresh VM, `track_changes=True` requests
dirty logging until the next save, trim or mark. This trades more
expensive guest writes for less snapshot work. Check reply["tracking"].

#### Box.begin_snapshot

```python
begin_snapshot(name, *, warmup=None, warmup_op='exec', precise=True, timeout_ms=10000,
    incremental=True, track_changes=False)
```

Capture now and finish the durable save in the background.

The VM may continue or close immediately. Call `pending.result()` or
await pending to receive the Snapshot and surface any storage error.

#### Box.save_volume

```python
save_volume(name)
```

Publish the current /data filesystem under a new immutable name.

#### Box.restore

```python
restore(name)
```

Replace the VM with a named snapshot of the same configuration.

#### Box.info

```python
info()
```

Current configuration and lifecycle state, without running a guest tool.

#### Box.metrics

```python
metrics()
```

Read Linux controller time and available KVM counters without entering the guest.

#### Box.pause

```python
pause()
```

Stop the virtual CPUs until `resume()`.

#### Box.resume

```python
resume()
```

Continue after `pause()`.

#### Box.park

```python
park(name, *, warmup=None, warmup_op='exec', precise=True, timeout_ms=10000, durable=True,
    incremental=True)
```

Save, then release the KVM instance. Use `restore(name)` to resume it.

#### Box.boot

```python
boot()
```

Start a new VM with the same settings after `stop()`.

#### Box.stop

```python
stop()
```

Discard the VM and keep this session open for `boot()` or `restore()`.

#### Box.delete

```python
delete(name)
```

Delete a named snapshot of this configuration.

#### Box.snapshots

```python
snapshots()
```

List only on-disk checkpoints compatible with this configuration.

#### Box.mark

```python
mark()
```

Create one volatile rollback point for this session.

#### Box.rewind

```python
rewind()
```

Undo changes since `mark()`, or since the last snapshot restore.

#### Box.unmark

```python
unmark()
```

Release the rollback point, retaining current guest state.

#### Box.create_savepoint

```python
create_savepoint()
```

Return the ticket for a new VM rollback point. Finish the newest ticket first.

#### Box.rollback

```python
rollback(ticket)
```

Restore the newest savepoint and remove it, preserving outer levels.

#### Box.release

```python
release(ticket)
```

Remove the newest savepoint and retain changes within its parent.

#### Box.savepoint

```python
savepoint()
```

Hold the session lock and undo this level unless committed on a clean exit.

Up to 16 nested levels may coexist with a regular mark. Published
snapshots, branches and output seen by a caller survive rollback.

#### Box.attempt

```python
attempt()
```

Undo speculative changes unless `commit()` is called and the block exits cleanly.

Hold the session lock until exit. Output already returned and separately
published files or branches are outside the scope of a VM rewind.

#### Box.populate_memory

```python
populate_memory(mib, *, offset_mib=0, workers=4)
```

Allocate a range of fresh RAM before a known memory-intensive job.

Offsets count RAM, skipping the x86 MMIO gap. This can consume the
full range on the host. A later guest free-page report may release
unused pages. For a restored VM use `prefetch_memory` or `prepare_writes`.

#### Box.prefetch_memory

```python
prefetch_memory(max_mib=65536, *, workers=2, resident_only=False)
```

Prepare stage-2 read translations for a large restored working set.

Walk allocated checkpoint RAM in address order, skipping sparse holes.
The requested budget limits bytes submitted to KVM. The returned
`prefetched_kib` counts completed translations, including existing ones.
No guest code runs. Use only if most of the heap will be touched.
Workers are capped by the VM's vCPU count and the size of each run.

#### Box.prepare_writes

```python
prepare_writes(max_mib, *, workers=4, resident_only=True)
```

Privately copy up to `max_mib` of backed RAM in a stopped restore.

For a large write-heavy job on many CPUs. This spends RAM to reduce
copy-on-write faults while vCPUs are running. It can also increase
the cost of later checkpoints and rewinds. Does not advance the VM.
`private_kib` counts pages prepared, including existing private copies.
By default skip pages absent from cache at the time of the check.
Set `resident_only=False` to include storage reads in preparation.

#### Box.trim

```python
trim(*, share_kernel=False)
```

Reclaim free pages. Optionally share verified kernel code between fresh VMs.

#### Box.put

```python
put(path, data, *, max_bytes=67108864)
```

Publish bytes or text in one atomic transfer. Linux only.

#### Box.open_artifact

```python
open_artifact(path, *, max_bytes=67108864)
```

Receive a sealed, seekable, independent file. Close with a with block.

#### Box.put_artifact

```python
put_artifact(path, artifact, *, max_bytes=67108864)
```

Forward a complete sealed artifact without reading it into Python.

The descriptor is borrowed. The caller retains the file and its
current position, including when a guest rejects the destination.

#### Box.get

```python
get(path, *, max_bytes=67108864)
```

Download a binary file. Use `open_artifact` to avoid a Python copy.

#### Box.template

```python
template(*, warmup=None, warmup_op='exec', precise=True, timeout_ms=10000, storage=None)
```

Freeze a VM for independent branching.

Memory templates use sealed memfd storage. With `storage="file"`, retain
an unlinked read-only file in the local state filesystem. This supports
reflink capture of large disks and trusts the host account like a named
checkpoint. Neither option is durable after the last descriptor closes.
Linux defaults to memory. Apple silicon requires `checkpoints=True`
and uses private file descriptors with copy-on-write branches.

#### Box.network_log

```python
network_log()
```

Decisions of this VM's network proxy so far, oldest first.

Each record has a time, action (allow, deny, error or close), host
and port. It never contains paths, headers or content.

#### Box.seal_template

```python
seal_template()
```

Seal the initial RAM of a seedable Linux VM once, without copying guest pages.

The source remains a live private branch. Its rewind target becomes
this checkpoint. Finish any mark or savepoint before sealing.

#### Box.fork

```python
fork(*, storage=None)
```

Start a writable branch. Older macOS versions use a temporary named checkpoint.

#### Box.closed

```python
closed
```

Whether the session has ended.

#### Box.close

```python
close()
```

End the VM and discard everything that was not saved.

### System

Direct Linux boot with a private raw root disk and a COM1 or Virtio console.

Supply a trusted kernel profile, or `kernel=None` for the compact system kernel.
Up to three additional drives have independent private write layers.
Execution advances during control calls. No host mount is attached.
Use `port="raw"` for a binary serial port or `port="agent"` with a provisioned
guest. `shell()` retains its operator console semantics. Use `exec()`, or
`agent_shell()` for a persistent unprivileged shell.

```python
System(disk, *, drives=(), kernel='ubuntu', memory=None, cpus=1, snapshot=None, boot_args='quiet
    loglevel=3 systemd.show_status=false', console='ttyS0', port=None, transport='auto',
    sparse_ram=None, page_policy='auto', prefetch=True, disk_mode='auto', link=None, clock=None,
    page_reporting=None, limits=None)
```

#### System.agent_shell

```python
agent_shell(source, **options)
```

Run a persistent shell cell as the guest service's unprivileged account.

#### System.save_disk

```python
save_disk(name, *, index=0)
```

Publish root (0) or an extra drive (1-3). Sync or shut down in the guest first.

### Serial

The console, the binary port and the power control of a System.

[wait_agent](#serialwait_agent) · [port_io](#serialport_io) · [console](#serialconsole) · [port_expect](#serialport_expect) · [expect](#serialexpect) · [wait_halt](#serialwait_halt) · [power_cycle](#serialpower_cycle) · [shell](#serialshell)

#### Serial.wait_agent

```python
wait_agent(*, timeout_ms=120000, poll_ms=50, max_bytes=1048576)
```

Run until the optional service opens its port and completes the handshake.

Return the consumed serial transcript, bounded by `max_bytes`. Send
no terminal input. A timeout does not retry or start any tool.

#### Serial.port_io

```python
port_io(data=b'', *, wait_ms=25, limit=262144, until=None, more_input=False)
```

Exchange bytes on the separate raw Virtio port. No tty processing.

Retry the unaccepted portion only. Drain `console()` if `console_full`.
Set `more_input` for an early return after the last input byte.
A marker stops the read right after its first occurrence in this slice.

#### Serial.console

```python
console(data=b'', *, wait_ms=25, limit=16384, until=None, more_input=False)
```

Advance for up to `wait_ms`, stopping early at a marker or a full buffer.

Input is raw. Retry data[result.accepted:] when the device is full.
For one slice, until can be 1–256 bytes or UTF-8 text. Use `expect()`
to match across slices. Set `more_input` while sending a longer input
to return when device space opens. Output may include control bytes.

#### Serial.port_expect

```python
port_expect(marker, *, data=b'', timeout_ms=10000, max_bytes=1048576, poll_ms=25)
```

Exchange a larger stream on a raw port until a marker is received.

Timeouts and console backpressure can follow a partial write. Use
`port_io()` directly when exact progress must survive interruptions.

#### Serial.expect

```python
expect(marker, *, data=b'', timeout_ms=10000, max_bytes=1048576, poll_ms=25)
```

Send bytes and collect through the chunk containing marker.

Timeout pauses the VM. It does not terminate a guest process. Input and
output use the guest's serial settings, including any terminal echo.

#### Serial.wait_halt

```python
wait_halt(data=b'', *, timeout_ms=60000, max_bytes=1048576, poll_ms=100)
```

Advance the serial guest until it requests reset, poweroff or otherwise halts.

Send only the supplied bytes. A wait deadline or output limit can
occur after input was consumed. Continue waiting without resending.

#### Serial.power_cycle

```python
power_cycle(*, force=False)
```

Start a fresh kernel on these private disks, discarding guest RAM.

Normally requires a halted guest. `force=True` is equivalent to cutting
power to a running machine and may lose data still in guest caches.

#### Serial.shell

```python
shell(command, *, timeout_ms=10000, max_bytes=1048576)
```

Run one command in a fresh /bin/sh on a ready, trusted fixture console.

The serial line merges stdout, stderr and any concurrent console output.
For login prompts or arbitrary binary protocols use `console()` or `expect()`.

### ToolError

A completed, unsuccessful tool call. All the output is on result.

## Undo and copies

### Attempt

Request that a clean exit from an attempt or a savepoint keep the changes.

#### Attempt.commit

```python
commit()
```

Keep the changes if the block ends without an exception.

### Template

Reusable RAM, CPU and device state. Children outlive both template and source.

#### Template.branch

```python
branch(*, copy_disk=False, link=None)
```

Create a new KVM instance. Use `copy_disk=True` to put writes in a private file.

Both template types prefer private RAM for disk changes where supported.
`copy_disk=True` uses working files and tries to share the original extents.

#### Template.trained

```python
trained(exercise, *, precise=True)
```

Learn a real sequence of calls on a disposable branch.

The trusted Python callback receives a private VM and runs once. Raise
on failure. The returned template shares the unchanged backing file with
this one, and has a separate, bounded list of page numbers for prefetch.

#### Template.rollouts

```python
rollouts(size=1, *, language='exec', warmup=None, timeout_ms=10000)
```

Fixed workers for one trust domain. Rewind to the sealed seed after each trial.

#### Template.sessions

```python
sessions(size=1, *, probe=':')
```

Reusable interactive VMs within one trust domain. Rewind on clean return.

A prepared controller serves multiple checkouts. Use `pool()` instead
when each guest must have a fresh VM process. An optional command
or trusted callback runs before the first checkout and is rolled back.

#### Template.pool

```python
pool(size, *, warmup=':', probe=None)
```

Keep single-use branches ready for checkout.

Run the optional trusted probe (command or callback) and rewind its
changes before running the warmup command. Warmup changes persist.
Systems without a ready tool service support only a callback probe.

#### Template.close

```python
close()
```

Prevent new branches. Existing ones continue.

### Rollouts

A fixed-size set of private VMs reset after every evaluation.

A worker belongs to a single trusted operator and workload. Use separate
processes and fresh guests for different security domains. No controller
is returned to the caller. A broken worker is discarded without replaying
a command, and its replacement starts from the original sealed state.

[run](#rolloutsrun) · [steps](#rolloutssteps) · [imap](#rolloutsimap) · [map](#rolloutsmap) · [plans](#rolloutsplans) · [abort](#rolloutsabort) · [close](#rolloutsclose)

#### Rollouts.run

```python
run(command, *, language=None, **options)
```

One command or mixed group, returned only after the worker completed rollback.

#### Rollouts.steps

```python
steps(requests, *, changes=False, **capture_options)
```

Run an ordered tool batch on one worker. All steps run, even after a guest error.

#### Rollouts.imap

```python
imap(commands, **options)
```

Yield completed trials in input order with at most twice size queued.

#### Rollouts.map

```python
map(commands, **options)
```

Evaluate a list of commands and return the results in order.

#### Rollouts.plans

```python
plans(batches, **options)
```

Evaluate several independent lists of tool calls, preserving input order.

#### Rollouts.abort

```python
abort()
```

Stop all in-flight calls. Close the group before releasing ownership.

#### Rollouts.close

```python
close()
```

End all workers.

### Outcome

Ordered replies and optional workspace contents captured before rollback.

#### Outcome.ok

```python
ok
```

Whether every reply succeeded.

### Sessions

Bounded interactive sessions. Release waits for successful rollback.

#### Sessions.acquire

```python
acquire(timeout=None)
```

Wait for a ready branch, then destroy it on exit, even on failure.

### Pool

Bounded single-use VMs. A spent VM is destroyed before replacement.

#### Pool.available

```python
available
```

Current ready count, excluding pending and failed preparations.

#### Pool.acquire

```python
acquire(timeout=None)
```

Wait for a ready branch, then destroy it on exit, even on failure.

#### Pool.close

```python
close()
```

Stop preparing VMs. One in use stays valid until its block ends.

### Snapshot

Snapshot(image: 'str', name: 'str', memory: 'int' = 64, cpus: 'int' = 1, workspace: 'str | None' = None, volume: 'str | None' = None, docker: 'bool' = False, kernel: 'str | None' = None, system: 'bool' = False, `link_side`: 'int' = 0, drives: 'tuple[str, ...]' = ())

```python
Snapshot(image, name, memory=64, cpus=1, workspace=None, volume=None, docker=False, kernel=None,
    system=False, link_side=0, drives=())
```

#### Snapshot.filename

```python
filename
```

The name of the file in state/, which also encodes the configuration.

#### Snapshot.list

```python
Snapshot.list(image=None)
```

List saved VMs, optionally of one image.

#### Snapshot.branch

```python
branch(*, link=None, disk_mode='auto', clock=None, allow_hosts=None, limits=None)
```

Restore independently. Use `disk_mode`='memory' for a private RAM overlay on each disk.

A checkpoint never stores network permission. Pass `allow_hosts` again
for a VM saved with it, or the restored guest stays offline.

## Processes and connections

### Job

A numbered slot. After a restore the slot follows the restored process.

#### Job.poll

```python
poll(*, wait_ms=0, limit=16384, base64=False)
```

Return exit status or `running=True` and the latest bytes of each log.

#### Job.wait

```python
wait(timeout_ms=10000, **options)
```

Wait for exit up to `timeout_ms` of guest execution. Return a result even on failure.

#### Job.pause

```python
pause(*, timeout_ms=5000)
```

Wait for the guest kernel to freeze this service and its descendants.

#### Job.resume

```python
resume()
```

Let the service run on subsequent guest calls.

#### Job.stop

```python
stop(*, limit=16384, base64=False)
```

Stop the entire tree and release its slot, retaining the final logs in the reply.

### Process

Snapshot-aware stdin, stdout and stderr. No host buffers or PID-based control.

[start](#processstart) · [io](#processio) · [communicate](#processcommunicate) · [signal](#processsignal) · [pause](#processpause) · [resume](#processresume) · [interrupt](#processinterrupt) · [terminate](#processterminate) · [kill](#processkill) · [close](#processclose)

#### Process.start

```python
Process.start(vm, command, *, cwd='', env=None, slot=0)
```

Start a program. `Box.popen()` calls this.

#### Process.io

```python
io(data=b'', *, wait_ms=25, limit=65536, shutdown=False, max_bytes=None, readline=False)
```

Exchange a prefix. shutdown applies only after the full input is accepted.

limit bounds each output separately. `max_bytes` optionally limits their sum.
With `max_bytes=0`, probe `output_pending` without consuming unread bytes.
readline returns at most one LF-terminated stdout line or a prefix of
up to 4096 bytes. No read-ahead. Stderr is independent.

#### Process.communicate

```python
communicate(data=b'', *, timeout_ms=10000, max_bytes=8388608)
```

Pump all pipes, close stdin and collect bounded output until exit and EOF.

Timeout, overflow and pause exceptions carry partial, a ProcessChunk.
Reuse this handle, passing data[error.accepted:] for byte inputs.
The process may close stdin early. Check accepted on success too.

#### Process.signal

```python
signal(action, *, timeout_ms=5000)
```

Interrupt or terminate the root, or pause, resume or kill the tree.

#### Process.pause

```python
pause(*, timeout_ms=5000)
```

Stop the process tree until `resume()`.

#### Process.resume

```python
resume()
```

Continue after `pause()`.

#### Process.interrupt

```python
interrupt()
```

Send SIGINT.

#### Process.terminate

```python
terminate()
```

Send SIGTERM.

#### Process.kill

```python
kill()
```

Send SIGKILL to the process tree.

#### Process.close

```python
close()
```

End the process tree and free its slot.

### ProcessChunk

Bytes consumed by this call. A process can exit before both pipes reach EOF.

#### ProcessChunk.running

```python
running
```

Whether the process is still there.

#### ProcessChunk.returncode

```python
returncode
```

The exit status, or None while it runs.

#### ProcessChunk.done

```python
done
```

Whether it has ended and both streams are read.

### Connection

A handle by ID, with no prefetched bytes or hidden host socket.

[connect](#connectionconnect) · [io](#connectionio) · [sendall](#connectionsendall) · [recv](#connectionrecv) · [readexactly](#connectionreadexactly) · [shutdown_write](#connectionshutdown_write) · [close](#connectionclose)

#### Connection.connect

```python
Connection.connect(vm, port, timeout_ms)
```

Open a connection. `Box.connect()` calls this.

#### Connection.io

```python
io(data=b'', *, wait_ms=25, limit=65536, receive=True, shutdown=False)
```

Poll for reads and writes together. No data by `wait_ms` is a normal result.

#### Connection.sendall

```python
sendall(data, *, timeout_ms=10000)
```

Write without consuming response bytes. Use io for simultaneous large transfers.

#### Connection.recv

```python
recv(size=65536, *, timeout_ms=10000)
```

Receive a prefix. Empty bytes mean EOF. An expired wait raises StreamTimeout.

#### Connection.readexactly

```python
readexactly(size, *, timeout_ms=10000)
```

Consume exactly size bytes without reading ahead across a VM checkpoint.

#### Connection.shutdown_write

```python
shutdown_write()
```

Close the sending side and keep reading.

#### Connection.close

```python
close()
```

Close the connection in the guest.

### Transfer

One bounded, full-duplex poll. Only the accepted prefix was sent.

### Response

Response(status: int, reason: str, headers: tuple[tuple[str, str], ...], body: bytes)

#### Response.text

```python
text
```

The body, decoded as UTF-8.

#### Response.json

```python
json()
```

Decode the body as JSON.

### LanguageServer

Language Server Protocol over stdin and stdout of a guest process.

Paths are relative to /workspace. The optional cwd selects the project
root. The latest operation's notifications and stderr are available as
events and stderr. They are delivered history, not a pending input queue.

[start](#languageserverstart) · [request](#languageserverrequest) · [notify](#languageservernotify) · [wait_for](#languageserverwait_for) · [open_document](#languageserveropen_document) · [change_document](#languageserverchange_document) · [close_document](#languageserverclose_document) · [hover](#languageserverhover) · [definition](#languageserverdefinition) · [references](#languageserverreferences) · [completion](#languageservercompletion) · [symbols](#languageserversymbols) · [diagnostics](#languageserverdiagnostics) · [shutdown](#languageservershutdown) · [close](#languageserverclose)

#### LanguageServer.start

```python
LanguageServer.start(vm, command, *, cwd='', env=None, slot=0, initialization_options=None,
    capabilities=None, timeout_ms=30000, max_bytes=8388608)
```

Start and initialize a server. `Box.lsp()` calls this.

#### LanguageServer.request

```python
request(method, params=None, *, timeout_ms=30000)
```

Send a request and return its result.

#### LanguageServer.notify

```python
notify(method, params=None, *, timeout_ms=30000)
```

Send a notification, which has no reply.

#### LanguageServer.wait_for

```python
wait_for(method, *, timeout_ms=30000)
```

Wait for a new notification. Inspect events for those already delivered.

A timeout at a clean message boundary leaves the process usable.

#### LanguageServer.open_document

```python
open_document(path, language_id, *, text=None, version=1, **options)
```

Open a document. Without text, its file is read from the workspace.

#### LanguageServer.change_document

```python
change_document(path, text, *, version, **options)
```

Replace the open buffer. Explicitly write to the guest disk when desired.

#### LanguageServer.close_document

```python
close_document(path, **options)
```

Close an open document.

#### LanguageServer.hover

```python
hover(path, line, character, **options)
```

Describe the symbol at a position.

#### LanguageServer.definition

```python
definition(path, line, character, **options)
```

Find where the symbol at a position is defined.

#### LanguageServer.references

```python
references(path, line, character, *, include_declaration=True, **options)
```

Find the uses of the symbol at a position.

#### LanguageServer.completion

```python
completion(path, line, character, **options)
```

List completions at a position.

#### LanguageServer.symbols

```python
symbols(path, **options)
```

List the symbols of a document.

#### LanguageServer.diagnostics

```python
diagnostics(path, **options)
```

Return errors and warnings of a document.

#### LanguageServer.shutdown

```python
shutdown(*, timeout_ms=30000)
```

Request a clean server exit and release its process slot.

#### LanguageServer.close

```python
close()
```

End the server and its process tree.

## Files and disks

### ChangeSet

Immutable file and link contents, independent of any VM or host checkout.

#### ChangeSet.reverse

```python
reverse()
```

Return the change set that undoes this one.

#### ChangeSet.diff

```python
diff(*, context=3, object_format='sha1')
```

Generate an unapplied patch for review, including executable modes and binary literals.

Like Git, the patch tracks files and links. Empty directories, hard-link
relationships, owners, timestamps and non-executable mode bits are omitted.

### FileChange

FileChange(path: 'str', original: 'Version | None', current: 'Version | None')

#### FileChange.action

```python
action
```

What happened to the path, such as added or modified.

#### FileChange.reverse

```python
reverse()
```

Return the change that undoes this one.

### Volume

Volume(name: 'str')

```python
Volume(name)
```

[filename](#volumefilename) · [import_raw](#volumeimport_raw) · [export_raw](#volumeexport_raw) · [import_qcow2](#volumeimport_qcow2) · [export_qcow2](#volumeexport_qcow2) · [agent_seed](#volumeagent_seed) · [nocloud](#volumenocloud) · [create](#volumecreate) · [list](#volumelist)

#### Volume.filename

```python
filename
```

The name of the file in state/.

#### Volume.import_raw

```python
Volume.import_raw(name, path)
```

Create an immutable local disk from a closed raw image file.

#### Volume.export_raw

```python
export_raw(path)
```

Copy the raw image to a new private file, never overwriting a path.

#### Volume.import_qcow2

```python
Volume.import_qcow2(name, path)
```

Import the active view of a standalone, closed QCOW2 disk.

#### Volume.export_qcow2

```python
export_qcow2(path)
```

Write a new sparse, standalone QCOW2 v3 disk with no backing file.

#### Volume.agent_seed

```python
Volume.agent_seed(name, *, instance_id=None, hostname=None, network_config=None, vmgenid=None)
```

Provision the guest service in a trusted, systemd-based x86-64 cloud image.

Optional vmgenid is a trusted matching Linux module installed inside
this guest. Use `port="agent"` when booting the attached NoCloud seed.

#### Volume.nocloud

```python
Volume.nocloud(name, *, user_data, instance_id=None, hostname=None, network_config=None,
    vendor_data=None)
```

Create a private cloud-init NoCloud seed. Attach as an extra drive.

#### Volume.create

```python
Volume.create(name, size_mib=512)
```

Format a new blank file only. The host never mounts a guest filesystem.

#### Volume.list

```python
Volume.list()
```

List all volumes.

## Groups and containers

### Link

An isolated Ethernet pair with no gateway. Pass left and right to two VMs.

Closing the Link closes unused endpoints. Once claimed, each end belongs
to its VM. Creating a branch never duplicates a live endpoint.

```python
Link()
```

#### Link.close

```python
close()
```

Close both ends that no VM has claimed.

### Cluster

A fixed-size set of Linux VMs sharing a private, checkpointable network.

The cluster owns member lifetimes. Add all members before taking a
checkpoint. Operations on a member use the ordinary Box/System API.

```python
Cluster(size=2, *, workers=4)
```

[size](#clustersize) · [names](#clusternames) · [address](#clusteraddress) · [add](#clusteradd) · [system](#clustersystem) · [keep_running](#clusterkeep_running) · [foreground](#clusterforeground) · [network](#clusternetwork) · [template](#clustertemplate) · [fork](#clusterfork) · [snapshot](#clustersnapshot) · [mark](#clustermark) · [rewind](#clusterrewind) · [unmark](#clusterunmark) · [attempt](#clusterattempt) · [close](#clusterclose)

#### Cluster.size

```python
size
```

The number of members this cluster was created for.

#### Cluster.names

```python
names
```

The names of the members in the order of their addresses.

#### Cluster.address

```python
address(name)
```

Return the address of a member in the private network.

#### Cluster.add

```python
add(name, image='alpine', **options)
```

Start an agent guest. The address follows insertion order.

#### Cluster.system

```python
system(name, disk, **options)
```

Start a full-system guest. Configure eth0 in the guest.

#### Cluster.keep_running

```python
keep_running(*names, slice_ms=10)
```

Advance selected guests (all by default). Yields their Runners.

#### Cluster.foreground

```python
foreground(name, *, slice_ms=10)
```

Yield one VM for synchronous work while all its peers make progress.

A completed write may still need TCP acknowledgements and CPU time
on the sender before a reader in another guest can see the bytes.

#### Cluster.network

```python
network()
```

Queued deliveries and switch counters at a coordinated stop.

#### Cluster.template

```python
template(*, storage='memory')
```

Capture CoW templates and pending frames, using memory or unlinked files.

#### Cluster.fork

```python
fork(*, storage='memory')
```

Clone a complete cluster, retaining established flows.

#### Cluster.snapshot

```python
snapshot(name)
```

Publish a durable checkpoint of all members and in-flight frames.

#### Cluster.mark

```python
mark()
```

Set a repeatable, in-place rollback point for this entire cluster.

#### Cluster.rewind

```python
rewind()
```

Undo changes in all members and in both directions on every port.

#### Cluster.unmark

```python
unmark()
```

Keep current changes and discard the cluster mark.

#### Cluster.attempt

```python
attempt()
```

Restore the whole cluster unless `commit()` is followed by clean exit.

The controllers can keep running inside this block. As with individual
marks, use a single transaction owner. Already published output and
external effects are outside the rollback boundary.

#### Cluster.close

```python
close()
```

End all members.

### ClusterTemplate

Reusable sealed member templates plus an immutable Ethernet queue snapshot.

#### ClusterTemplate.names

```python
names
```

The names of the members.

#### ClusterTemplate.queued_packets

```python
queued_packets
```

The number of packets captured in the network.

#### ClusterTemplate.trained_pages

```python
trained_pages
```

Per-member RAM page counts used for branch preparation.

#### ClusterTemplate.trained

```python
trained(exercise, *, precise=True, workers=4)
```

Learn page hints on a disposable copy of the complete cluster.

The callback receives only the new group. Its VMs, network traffic
and disk writes are discarded. The original packets stay queued
for every subsequent branch. Exercise all members in the callback.

#### ClusterTemplate.branch

```python
branch(*, workers=4)
```

Create an independent cluster with the same names, addresses and queues.

#### ClusterTemplate.close

```python
close()
```

Prevent new branches. Existing ones continue.

### ClusterSnapshot

A private named cluster directory. Use only trusted state from this host.

```python
ClusterSnapshot(name)
```

#### ClusterSnapshot.list

```python
ClusterSnapshot.list()
```

List all saved clusters.

#### ClusterSnapshot.info

```python
info()
```

Return the members, sizes and network of the saved cluster.

#### ClusterSnapshot.branch

```python
branch(*, workers=4)
```

Open all member files and restore the switch before exposing any guest.

#### ClusterSnapshot.delete

```python
delete()
```

Remove the published name. Already-open clones remain independent.

### Containers

An offline engine in the guest. The CLI always targets its local socket.

[info](#containersinfo) · [images](#containersimages) · [build](#containersbuild) · [remove_image](#containersremove_image) · [load](#containersload) · [list](#containerslist) · [get](#containersget) · [run](#containersrun) · [run_many](#containersrun_many) · [start](#containersstart)

#### Containers.info

```python
info()
```

Return the engine's own description.

#### Containers.images

```python
images()
```

List the images in this VM.

#### Containers.build

```python
build(tag, *, context='', dockerfile='Dockerfile', build_args=None, target=None, no_cache=False,
    timeout_ms=120000, limit=65536)
```

Build from a guest workspace directory with the VM's offline BuildKit.

#### Containers.remove_image

```python
remove_image(image)
```

Remove an image.

#### Containers.load

```python
load(distribution)
```

Return a guest-local image, importing the packaged rootfs on Linux.

#### Containers.list

```python
list(*, all=False)
```

List running containers, or all of them.

#### Containers.get

```python
get(identifier)
```

Return a handle to an existing container.

#### Containers.run

```python
run(image, command=None, *, stdin=None, timeout_ms=60000, limit=16384, capture='head',
    **options)
```

Run once and return the normal exec result, including nonzero exit codes.

#### Containers.run_many

```python
run_many(image, commands, *, concurrency=4, timeout_ms=60000, limit=16384, first_slot=1,
    **options)
```

Run offline sibling containers in waves, with ordered results and bounded logs.

#### Containers.start

```python
start(image, command=None, **options)
```

Start a detached container. Use the returned handle as a context manager.

### Container

A container in the guest's engine. A with block removes it at the end.

[exec](#containerexec) · [inspect](#containerinspect) · [pause](#containerpause) · [resume](#containerresume) · [logs](#containerlogs) · [stats](#containerstats) · [restart](#containerrestart) · [remove](#containerremove)

#### Container.exec

```python
exec(command, *, stdin=None, env=None, timeout_ms=60000, limit=16384, capture='head',
    remove_on_timeout=False)
```

Timeout stops the CLI. Set `remove_on_timeout` to destroy the container too.

#### Container.inspect

```python
inspect()
```

Return the engine's full description of the container.

#### Container.pause

```python
pause()
```

Freeze all processes.

#### Container.resume

```python
resume()
```

Continue after `pause()`.

#### Container.logs

```python
logs(tail=100)
```

Return the last lines of output.

#### Container.stats

```python
stats()
```

Return the current resource usage.

#### Container.restart

```python
restart()
```

Stop and start the container.

#### Container.remove

```python
remove()
```

Remove the container, also while it runs.

<!-- nav -->

---

← [Command line reference](cli.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [How Bloodbox executes a tool](design.md) →

<!-- /nav -->
