# Forks and templates

<!-- toc -->
- [Fork a VM](#fork-a-vm)
- [Templates](#templates)
- [Rollouts](#rollouts)
  - [Score an edit with its test](#score-an-edit-with-its-test)
- [Sessions](#sessions)
- [Single-use pools](#single-use-pools)
- [Which one?](#which-one)
- [Many forks and memory](#many-forks-and-memory)
  - [Seal a large VM without a copy](#seal-a-large-vm-without-a-copy)
<!-- /toc -->

A fork is a second VM that starts as an exact copy of a running one. Unchanged memory is shared, so a copy costs only what it changes. You prepare a machine once, then try many things from the same starting point.

## Fork a VM

```python
from bloodbox import Box

with Box("alpine", checkpoints=True) as vm:
    vm.write("config", "stable")

    with vm.fork() as copy:
        copy.write("config", "experimental")
        print(copy.read("config"))  # => experimental

    print(vm.read("config"))  # => stable
```

Both machines are complete and independent. The fork can outlive the original. Running processes, open pipes and live interpreters continue in both.

> [!WARNING]
> A fork copies everything in memory, including passwords, keys and the random state of programs. Keep all forks in the trust domain of the original. The guest kernel gets fresh randomness, but a program that already generated a key has the same one in every fork. See [clones and identity](design.md#clocks-and-clone-identity).

## Templates

For many copies of the same state, freeze it once as a template. Each `branch()` is a new VM:

```python
vm.write("input", "start")

with vm.template() as template:
    vm.write("input", "changed later")

    with template.branch() as first, template.branch() as second:
        first.write("input", "mine")
        print(first.read("input"), second.read("input"))  # => mine start
```

The template keeps the state of the moment it was taken. It stays usable after the original VM has closed. Closing the template prevents new branches, and existing ones continue.

A template lives in memory. For a VM with a large disk on a file system with reflinks, such as XFS or Btrfs, `storage="file"` can be better. It uses an unnamed file that disappears with the last reference. For a template with a name, take a [snapshot](snapshots.md).

If all branches start with the same command, name it with `warmup`. Bloodbox runs it once in a discarded copy, learns which memory it needs and prepares that in each branch. [Performance](performance.md#prepare-the-first-command) has more on this.

## Rollouts

Rollouts evaluate many candidates from one state. A fixed group of VMs takes the work, and each goes back to the start after every task:

```python
vm.write("input", "start")

with vm.template() as template, template.rollouts(2) as workers:
    results = workers.map([
        "cat input; echo changed > input",
        "cat input",
    ])
    print([r["stdout"] for r in results])  # => ['start', 'start']
```

The second command does not see the change of the first, whichever worker runs it.

| Method | Use |
| --- | --- |
| `run(command)` | Evaluate one |
| `map(commands)` | Evaluate a list, results in order |
| `imap(commands)` | The same for a long or endless source, with a limited number in progress |
| `steps(requests, changes=True)` | Several tool calls, optionally with the [changes](files.md#export-your-changes) they made |
| `plans(...)` | Several such sequences |

### Score an edit with its test

With `language="steps"`, one task can write a file, test it and return data:

```python
def candidate(value):
    return [
        {"op": "write", "path": "answer", "data": str(value)},
        {"op": "exec", "cmd": 'test "$(cat answer)" = 42'},
        {"op": "read", "path": "answer"},
    ]

with vm.template() as template, template.rollouts(2, language="steps") as workers:
    rows = workers.map([candidate(41), candidate(42)], stop_on_error=False)
    print([r["ok"] for r in rows])  # => [False, True]
```

Other languages are `"exec"`, `"shell"`, `"python"` and `"javascript"`. A group can have up to 256 workers. If one breaks, it is discarded and its task is not repeated.

## Sessions

Rollouts need the whole task in advance. If the next step depends on the last answer, check out a VM from a session pool. It is reset when you return it:

```python
vm.write("input", "6")
vm.checked("shell", source="factor=7")

with vm.template() as template, template.sessions(1) as pool:
    for _ in range(2):
        with pool.acquire(timeout=10) as child:
            number = child.read("input")
            answer = child.shell(f"echo $(({number} * factor))")["stdout"]
            child.write("input", "99")
            print(answer)  # => 42
```

The second round gets the original file and shell again. `probe` is a command or function that checks each worker before its first use. `timeout` limits the wait for a free one.

A worker returns to the pool after a clean block, also when commands in it failed. After an exception, it is replaced by a new one. The pool uses the mark of its VMs, so use [savepoints](rollback.md#savepoints) or trials inside a session. Handles to the VM and its processes stop working once you have returned it.

## Single-use pools

A session VM is reused. If each task should get a machine that nobody has used before, take a `pool`. It prepares fresh branches in the background and destroys each after use:

```python
vm.write("input", "start")

with vm.template() as template:
    with template.pool(2, probe="test -s input", warmup=None) as pool:
        with pool.acquire(timeout=10) as child:
            child.write("input", "mine")
            print(child.read("input"))  # => mine
```

`warmup` is a command that runs in each branch and whose effects **stay**. `None` gives you an untouched branch. `pool.available` shows how many VMs are ready.

## Which one?

| | Reused | Interactive | Best for |
| --- | --- | --- | --- |
| [Fork](#fork-a-vm) | No | Yes | One alternative to the current state |
| [Template](#templates) | No | Yes | Several alternatives from one state |
| [Rollouts](#rollouts) | Yes, after a rewind | No | Scoring many prepared candidates |
| [Sessions](#sessions) | Yes, after a rewind | Yes | Many short tasks of one trusted program |
| [Pool](#single-use-pools) | Never | Yes | Tasks that need a machine of their own |

Rollouts and sessions reuse a machine. This is fast and gives each task a clean state, but it is not a boundary between customers. For that, use separate VMs.

[asyncio](asyncio.md) and [JavaScript](javascript.md) have the same features with small differences.

## Many forks and memory

Each branch adds only its own changes, but these add up. `restore="shared"` on the original VM keeps as much as possible shared, which suits many idle forks. `restore="copy"` gives each fork its own memory, which is faster for much work in few forks. The default chooses by size. The details are in [performance](performance.md#how-forks-get-their-memory).

### Seal a large VM without a copy

A template of a large VM copies its memory once. If you know before the boot that you will take exactly one, `seedable=True` avoids this on Linux:

```python
from bloodbox import Box

with Box("alpine", memory=192, seedable=True) as vm:
    vm.shell("stage=compiled")
    with vm.seal_template() as template:
        vm.shell("stage=tested")
        with template.branch() as other:
            print(other.shell("echo $stage")["stdout"])  # => compiled
    print(vm.shell("echo $stage")["stdout"])  # => tested
```

This works once per VM, and not with volumes, links, open marks or forced huge pages. Boot and first writes can be slower, so measure the whole job. For repeated captures, use `template()`. If sealing fails halfway, the VM stops and the reply says `running: False`.

<!-- nav -->

---

← [Undoing changes](rollback.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Snapshots](snapshots.md) →

<!-- /nav -->
