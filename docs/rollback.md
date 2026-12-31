# Undoing changes

<!-- toc -->
- [Which one do I need?](#which-one-do-i-need)
- [Trials](#trials)
- [Attempts](#attempts)
- [Marks](#marks)
- [Savepoints](#savepoints)
  - [Without a block](#without-a-block)
  - [What savepoints cost](#what-savepoints-cost)
- [What a rollback cannot undo](#what-a-rollback-cannot-undo)
<!-- /toc -->

An agent makes mistakes, and a failed command can leave more behind than a wrong file: a half-finished migration, a crashed server, an interpreter with wrong data. Bloodbox undoes all of it, because it puts back the **whole machine**: files, memory, processes and open connections inside the guest.

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/branches-dark.svg">
    <img src="../assets/branches-light.svg" width="860" alt="A virtual machine is prepared and saved as a snapshot. Two forks try different fixes, one passes its tests and one is discarded. A trial is undone. The original machine continues unchanged.">
  </picture>
</p>

## Which one do I need?

| You want to | Use |
| --- | --- |
| Run one command without keeping its effects | [`trial`](#trials) |
| Make several calls and then decide | [`attempt`](#attempts) |
| Return to the same point again and again | [`mark` and `rewind`](#marks) |
| Nest decisions inside each other | [`savepoint`](#savepoints) |
| Edit files and keep them only if a check passes | [`patch` or `apply`](files.md#edit-and-test-in-one-step) |
| Try alternatives next to each other | [Forks and templates](forks.md) |
| Return after your program has ended | [Snapshots](snapshots.md) |

> [!NOTE]
> On macOS, open the VM with `checkpoints=True` to use the methods on this page.

## Trials

A trial runs one command and always undoes it, also when it succeeds. You keep the output:

```python
vm.write("counter", "1")
result = vm.trial("echo 7 > counter && cat counter")

print(result["stdout"])  # => 7
print(vm.read("counter"))  # => 1
```

`language` selects what to run: `"exec"` is the default, `"shell"`, `"python"` and `"javascript"` run a [cell](commands.md#live-interpreters), and `"steps"` runs a [group of files and commands](commands.md#combine-files-and-commands):

```python
result = vm.trial([
    {"op": "write", "path": "answer", "data": "42"},
    {"op": "exec", "cmd": 'test "$(cat answer)" = 42'},
], language="steps")

print(result["ok"], vm.exec("test -e answer")["ok"])  # => True False
```

`rewind_us` in the result shows how long the undo took.

## Attempts

An attempt covers as many calls as you like. Unless you commit, everything inside it is undone:

```python
vm.write("version", "1")

with vm.attempt() as attempt:
    vm.write("version", "2")
    if vm.exec('test "$(cat version)" -gt 1')["ok"]:
        attempt.commit()

print(vm.read("version"))  # => 2
```

If the block ends with an exception, the changes are undone even after a `commit()`. Other threads cannot use the VM until the block ends.

## Marks

A mark is one point in time that you can return to repeatedly, for example between test cases:

```python
vm.write("db", "fresh")
vm.mark()

for case in ("a", "b"):
    vm.write("db", case)
    vm.rewind()

print(vm.read("db"))  # => fresh
vm.unmark()
```

`rewind()` keeps the mark. `unmark()` removes it and keeps the current state. A VM has one mark at a time. A VM that you opened from a snapshot returns to that snapshot if it has no mark.

## Savepoints

Savepoints nest up to 16 levels deep. Each level decides about its own changes, and the outer level decides whether any of them survive:

```python
vm.write("plan", "base")

with vm.savepoint() as outer:
    vm.write("plan", "first")

    with vm.savepoint():
        vm.write("plan", "rejected")
    print(vm.read("plan"))  # => first

    with vm.savepoint() as inner:
        vm.write("plan", "accepted")
        inner.commit()

    outer.commit()

print(vm.read("plan"))  # => accepted
```

### Without a block

If the decision is made elsewhere, for example by a model, use tickets:

| Action | Python | JavaScript | [MCP](mcp.md) and [JSON Lines](protocol.md) |
| --- | --- | --- | --- |
| Create | `ticket = vm.create_savepoint()` | `const ticket = await vm.createSavepoint()` | `savepoint` |
| Undo and close | `vm.rollback(ticket)` | `await vm.rollback(ticket)` | `rollback` |
| Keep and close | `vm.release(ticket)` | `await vm.release(ticket)` | `release` |

Close the newest ticket first. An old ticket or a 17th level fails and changes nothing. A ticket belongs to the session that created it, and forks and snapshots start without any. Finish all levels before you use `rewind` or `unmark`.

### What savepoints cost

A savepoint stores only what changes after it, and equal pages are shared between levels. The more a level changes, the more memory it takes. On Linux, `info()` reports the totals of all open levels:

| Field | Meaning |
| --- | --- |
| `savepoint_depth` | Number of open levels |
| `savepoint_memory_bytes` | Copied memory and bookkeeping |
| `savepoint_shared_bytes` | Memory that is shared with other levels instead of copied |
| `savepoint_disk_bytes` | Changed disk data. For file-backed disks, file system blocks, which can overlap |
| `savepoint_disk_shared_bytes` | Memory-backed disk data reused from older levels |

These are logical sizes. To see the real use of host memory, measure the PSS of the process.

## What a rollback cannot undo

A rollback changes the VM and nothing else:

- **Output you already have.** Your variables and the text a model has read stay.
- **Effects outside.** A request to an [allowed host](network.md) has arrived. Network connections are closed by a rollback.
- **Other machines.** Forks, snapshots and exported files stay as they are.

A VM with a [private link](clusters.md) or an open [terminal](processes.md#terminals) may refuse to create an undo point. Close the terminal, or work in a fork. To roll back linked VMs together, use a [cluster](clusters.md#roll-back-a-cluster).

If a rollback itself fails, the VM ends rather than continue in a mixed state. Start a new one or open a snapshot.

<!-- nav -->

---

← [Language servers](language-servers.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Forks and templates](forks.md) →

<!-- /nav -->
