# Snapshots

<!-- toc -->
- [Save and open](#save-and-open)
- [Find snapshots](#find-snapshots)
- [Go back to a snapshot](#go-back-to-a-snapshot)
- [Park a VM](#park-a-vm)
- [Save in the background](#save-in-the-background)
- [Make opening faster](#make-opening-faster)
- [What a snapshot needs](#what-a-snapshot-needs)
- [How saves stay small](#how-saves-stay-small)
- [Snapshot commands](#snapshot-commands)
<!-- /toc -->

A snapshot stores a running VM on disk under a name: memory, CPU state, private disks and all processes. You can open it as often as you like, also after a restart of the host.

## Save and open

```python
from uuid import uuid4
from bloodbox import Box

name = "ready-" + uuid4().hex

with Box("alpine") as vm:
    vm.write("greeting", "hello")
    vm.snapshot(name)

with Box("alpine", snapshot=name) as copy:
    print(copy.read("greeting"))  # => hello
    copy.delete(name)
```

Each VM that you open is independent and leaves the snapshot unchanged. Names can have up to 48 letters, digits, underscores and hyphens. An existing name is never overwritten.

From the command line:

<!-- run: hello world -->
```sh
name="docs-$RANDOM$RANDOM"
./bloodbox snapshot create alpine "$name" --setup 'echo hello world > greeting'
./bloodbox snapshot run alpine "$name" 'cat greeting'
./bloodbox snapshot delete alpine "$name"
```

> [!CAUTION]
> A snapshot contains the complete memory of the guest in plain text, including secrets. Protect the `state` directory, and never open a snapshot from someone you do not trust.

## Find snapshots

A snapshot belongs to its configuration: image, memory, CPUs, kernel, workspace and volumes have to match when you open it. `Snapshot.list` finds them, and `branch()` opens one with the right settings:

```python
from uuid import uuid4
from bloodbox import Box, Snapshot

name = "listed-" + uuid4().hex
with Box("alpine", memory=128) as vm:
    vm.snapshot(name)

found = next(s for s in Snapshot.list(image="alpine") if s.name == name)
print(found.memory)  # => 128

with found.branch() as copy:
    print(copy.exec("true")["ok"])  # => True

found.delete()
```

Deleting removes the name. VMs that are open continue and can still rewind.

## Go back to a snapshot

`restore` returns the current VM to a snapshot, including one it did not start from:

```python
from uuid import uuid4

name = "base-" + uuid4().hex
vm.write("result", "first")
vm.snapshot(name)
vm.write("result", "second")
vm.restore(name)
print(vm.read("result"))  # => first
vm.delete(name)
```

For frequent returns to the same point, a [mark](rollback.md#marks) is faster, because it needs no disk.

## Park a VM

A VM that waits for a person or a long model call can give its memory back. `park` saves it and frees the machine, `restore` continues exactly there:

```python
from uuid import uuid4

name = "parked-" + uuid4().hex
vm.shell("step=3")
vm.park(name)

vm.restore(name)
print(vm.shell('echo "$step"')["stdout"])  # => 3
vm.delete(name)
```

## Save in the background

`snapshot` returns when the data is safely on the disk. `begin_snapshot` captures the VM just as precisely, but writes it out while you continue:

```python
from uuid import uuid4

name = "background-" + uuid4().hex
vm.write("result", "captured")
pending = vm.begin_snapshot(name)
vm.write("result", "changed later")

saved = pending.result()
with saved.branch() as copy:
    print(copy.read("result"))  # => captured
saved.delete()
```

Always call `result()`. It reports errors such as a full disk. `durable=False` skips waiting for the disk altogether, so a crash of the host can lose the snapshot. Use it for things you can create again.

## Make opening faster

If you know the first command after opening, name it with `warmup`. It runs in a discarded copy, and the snapshot remembers which memory it needed. This does not work in a VM with `allow_hosts` or a private link.

```python
from uuid import uuid4

name = "warm-" + uuid4().hex
vm.write("status", "ok")
vm.snapshot(name, warmup="cat status")
vm.delete(name)
```

## What a snapshot needs

A snapshot contains the writable disks. The image, kernel and packed workspace are not included and must still exist unchanged. After an upgrade of Bloodbox or a rebuilt image, create your snapshots again. They are not meant for moving VMs between different computers.

A saved snapshot does not include [network permission](network.md#forks-and-rollback). Pass `allow_hosts` to `branch()` again.

## How saves stay small

A snapshot can share disk space with the [saved boot state](performance.md#cached-startup) even on the first save. You can still open the snapshot if the boot state or an earlier snapshot is deleted. The `snapshot_method` field in the reply tells you how Bloodbox saved the memory.

| Method | Meaning |
| --- | --- |
| `full` | All memory was written, without empty areas |
| `kernel` | Unchanged kernel code was reused |
| `boot` | Long runs of unchanged memory share disk blocks with the saved boot state |
| `backing` | The snapshot the VM was opened from was cloned, and only changes were written |
| `previous` | The last save was reused where its pages were equal |
| `tracked` | The last save was cloned and only tracked changes were written |

`ram_written_bytes` counts the memory written, and `reflink` tells whether the file system could clone. On Linux, `boot` is available for durable saves of VMs with up to 512 MiB of RAM on file systems that support reflinks. If much has changed since boot, a later save can reuse the previous snapshot instead.

`track_changes=True` records changes for the next save, which speeds that up but can slow the work in between. `incremental=False` writes everything again.

## Snapshot commands

| Command | Effect |
| --- | --- |
| `snapshot create IMAGE NAME --setup CMD` | Boot, run a command and save the result |
| `snapshot run IMAGE NAME CMD` | Run a command in a copy and discard it |
| `snapshot clone IMAGE NAME NEW --setup CMD` | Continue from one snapshot and save another |
| `snapshot diff IMAGE NAME` | Print the workspace changes as a Git patch |
| `snapshot verify IMAGE NAME` | Check that it can be opened |
| `snapshot list`, `show`, `delete` | Manage them |

<!-- nav -->

---

← [Forks and templates](forks.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Remembering slow commands](remember.md) →

<!-- /nav -->
