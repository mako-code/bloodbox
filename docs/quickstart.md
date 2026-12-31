# Quickstart

<!-- toc -->
- [Run a command](#run-a-command)
- [Start a VM from Python](#start-a-vm-from-python)
- [Work with files](#work-with-files)
- [Handle a failing command](#handle-a-failing-command)
- [Try something and undo it](#try-something-and-undo-it)
- [Fork a running machine](#fork-a-running-machine)
- [Keep a machine for later](#keep-a-machine-for-later)
- [Next steps](#next-steps)
<!-- /toc -->

In this guide you start a VM, work in it, and then use the feature that sets Bloodbox apart: you copy a running machine, try something risky in the copy, and keep or discard the result.

You need a finished [installation](installation.md). Run the examples from the root of the checkout.

## Run a command

The shortest way into a VM is the command line:

<!-- run: Alpine Linux -->
```sh
./bloodbox run alpine 'cat /etc/os-release'
```

Bloodbox starts a virtual machine with its own Linux kernel, runs the command, prints its output and discards the machine. The exit code is the one of your command.

## Start a VM from Python

A `Box` is one virtual machine. It stays alive until the `with` block ends:

```python
from bloodbox import Box

with Box("alpine") as vm:
    result = vm.exec("echo hello")
    print(result["stdout"])  # => hello
```

The guest has 64 MiB of memory, one virtual CPU and no network. It cannot see the files of your host.

> [!NOTE]
> The remaining examples on this page use `vm` for an open `Box`, and the rest of the documentation does the same. To follow along, put them inside the `with` block.

## Work with files

Commands start in `/workspace`. Write a file there, then run it:

```python
vm.write("add.sh", 'echo "$(( $1 + $2 ))"')

print(vm.exec("sh add.sh 2 3")["stdout"])  # => 5
print(vm.read("add.sh"))  # => echo "$(( $1 + $2 ))"
```

Paths are relative to `/workspace`. File methods refuse absolute paths and `..`, so a path that comes from a model cannot leave the workspace.

## Handle a failing command

A command that fails is a normal result, not an exception:

```python
result = vm.exec("ls missing")
print(result["ok"])  # => False
print(result["code"])  # => 1
print(result["stderr"])  # => ls: missing: No such file or directory
```

If you prefer an exception, use `checked`:

```python
from bloodbox import ToolError

try:
    vm.checked("exec", cmd="ls missing")
except ToolError as error:
    print(error.result["code"])  # => 1
```

## Try something and undo it

`trial` runs a command and then puts the whole machine back, including files, memory and processes:

```python
vm.write("data", "important")
result = vm.trial("rm data && ls | wc -l")

print(result["ok"])  # => True
print(vm.read("data"))  # => important
```

Use it to test an edit, a migration or a command that a model suggested.

## Fork a running machine

`fork` copies the VM while it runs. The copy has the same files, memory and open programs. From then on, both go their own way:

```python
from bloodbox import Box

with Box("alpine", checkpoints=True) as base:
    base.write("add.sh", 'echo "$(( $1 - $2 ))"\n')
    base.shell("run_test() { sh add.sh 7 3; }")

    with base.fork() as candidate:
        candidate.edit("add.sh", " - ", " + ")
        print(candidate.shell("run_test")["stdout"])  # => 10

    print(base.shell("run_test")["stdout"])  # => 4
```

`run_test` is a function in a live shell, not a file. The fork knows it too, because it has a copy of the shell's memory. The fix exists only in the fork.

On the [test host](status.md), a fork and its first command take about 26 ms.

## Keep a machine for later

A snapshot saves the VM to disk under a name. You can open it after your program has ended:

```python
from uuid import uuid4

name = "ready-" + uuid4().hex
vm.write("step", "dependencies installed")
vm.snapshot(name)

with Box("alpine", snapshot=name) as copy:
    print(copy.read("step"))  # => dependencies installed

vm.delete(name)
```

## Next steps

- [Virtual machines](vms.md) covers memory, CPUs, limits and the life of a VM.
- [Running commands](commands.md) goes through output, timeouts, groups of commands and live interpreters.
- [Undoing changes](rollback.md) helps you choose between a trial, a savepoint and a fork.
- [Connect an agent](mcp.md) gives a model its own VM through MCP.
- The [cookbook](cookbook.md) has complete solutions for common jobs.

<!-- nav -->

---

← [Installation](installation.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Virtual machines](vms.md) →

<!-- /nav -->
