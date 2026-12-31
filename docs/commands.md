# Running commands

<!-- toc -->
- [Run a command](#run-a-command)
  - [Directory, variables and input](#directory-variables-and-input)
  - [Bytes](#bytes)
- [Timeouts](#timeouts)
- [Limit the output](#limit-the-output)
  - [What a result contains](#what-a-result-contains)
- [Several commands at once](#several-commands-at-once)
- [Combine files and commands](#combine-files-and-commands)
- [Live interpreters](#live-interpreters)
  - [Run a cell without keeping its state](#run-a-cell-without-keeping-its-state)
- [Commands in parallel](#commands-in-parallel)
- [From the command line](#from-the-command-line)
<!-- /toc -->

`exec` is the method you will use most. It runs one command in the VM, waits for it to finish and returns everything it wrote.

## Run a command

Pass a string to run a shell script:

```python
result = vm.exec("echo one && echo two >&2")

print(result["ok"], result["code"])  # => True 0
print(result["stdout"])  # => one
print(result["stderr"])  # => two
```

Pass a list to run a program directly. No shell looks at the arguments, so you never have to quote data:

```python
name = "it's $HOME; rm -rf /"
print(vm.exec(["printf", "%s", name])["stdout"])  # => it's $HOME; rm -rf /
```

> [!TIP]
> Use a list whenever a part of the command comes from a user or a model.

Each command is a new process. Files stay for the next command, but variables, the working directory and background processes do not. When the main process ends, Bloodbox also ends everything it started. To keep state, use a [live interpreter](#live-interpreters) or a [background job](processes.md#background-jobs).

### Directory, variables and input

`cwd` is relative to `/workspace` and has to exist:

```python
vm.exec("mkdir -p src")
result = vm.exec('echo "$GREETING from $(pwd)"; cat', cwd="src",
                 env={"GREETING": "hello"}, stdin="and some input")
print(result["stdout"].split("\n"))  # => ['hello from /workspace/src', 'and some input']
```

The guest does not inherit any variable of your host. Images can define their own, such as `PATH` for a toolchain.

### Bytes

`exec` returns text and replaces invalid UTF-8. For binary data, use `exec_bytes`:

```python
result = vm.exec_bytes(["cat"], stdin=b"\x00\xff")
print(result["stdout"] == b"\x00\xff")  # => True
```

## Timeouts

A command may run for 10 seconds unless you set `timeout_ms`, up to 120,000:

```python
result = vm.exec("sleep 5", timeout_ms=200)
print(result["ok"], result["timed_out"])  # => False True
print(vm.exec("echo still here")["stdout"])  # => still here
```

After a timeout, the command and its children are gone and the VM is ready for the next request. For work that takes longer than two minutes, start a [background job](processes.md#background-jobs).

## Limit the output

A test run can print megabytes. Bloodbox returns at most `limit` bytes per stream, 16,384 by default, and tells you when it cut something:

```python
result = vm.exec("seq 1 100000", limit=1000)
print(result["stdout_truncated"], result["stdout_total_bytes"])  # => True 588895
```

`capture` chooses which part you get: `"head"` is the default, `"tail"` returns the end and `"head_tail"` some of both. Errors are mostly at the end, so `tail` is a good choice for builds and tests:

```python
result = vm.exec("seq 1 100000", limit=20, capture="tail")
print(result["stdout"].split()[-1])  # => 100000
```

`limit` can be up to 262,144. If you need a complete log, write it to a file and [read that](files.md).

### What a result contains

| Field | Meaning |
| --- | --- |
| `ok`, `code` | Whether the command succeeded, and its exit status |
| `stdout`, `stderr` | The two streams, separately |
| `stdout_bytes`, `stderr_bytes` | How many bytes you got, before the conversion to text |
| `stdout_truncated`, `stderr_truncated` | Whether something was cut |
| `stdout_total_bytes`, `stderr_total_bytes` | Only if something was cut: how many bytes the command wrote |
| `stdout_split`, `stderr_split` | Only with `head_tail`: the length of the first part |
| `timed_out` | Whether the time ran out |
| `elapsed_us` | Time in the controller. Your program also spends time on sending and decoding |

## Several commands at once

Each call costs a round trip. `exec_many` runs up to 128 commands in one request, in order, with one timeout for all of them:

```python
group = vm.exec_many(["mkdir -p out", "echo built > out/app", "cat out/app"])
print(group["ok"], group["results"][2]["stdout"])  # => True built
```

The group stops at the first failure and **undoes all of its changes**, like a transaction:

```python
vm.write("status", "clean")
failed = vm.exec_many(["printf changed > status", "exit 7", "touch skipped"])

print(failed["rolled_back"], len(failed["results"]))  # => True 2
print(vm.read("status"))  # => clean
```

| Option | Effect |
| --- | --- |
| `atomic=False` | Keep what the successful commands changed |
| `stop_on_error=False` | Continue after a failure, within the same timeout |
| `dry_run=True` | Return the output, then undo everything even on success |

An entry can be a string, a list, or a dictionary with `cmd` or `argv` and its own `cwd`, `env` and `stdin`. All inputs together may take 256 KiB. The output space is shared: each stream gets `min(limit, 262144 // count - 40)` bytes.

## Combine files and commands

`run_steps` does the same for a mix of file operations, commands and interpreter cells. This plan writes a price, calculates with it and checks the result. The check fails, so the file and the variable in the live shell are put back:

```python
vm.write("price", "5")
vm.shell("rate=2")

result = vm.run_steps([
    {"op": "write", "path": "price", "data": "7"},
    {"op": "shell", "source": "rate=3; echo $((rate * $(cat price))) > total"},
    {"op": "read", "path": "total"},
    {"op": "exec", "cmd": 'test "$(cat total)" -le 20'},
])

print(result["rolled_back"])  # => True
print(result["results"][2]["stdout"])  # => 21
print(vm.read("price"), vm.shell('echo "$rate"')["stdout"])  # => 5 2
```

| Step | Fields |
| --- | --- |
| `write` | `path`, `data` |
| `read` | `path`, optional byte `offset` |
| `exec` | `cmd` or `argv`, optional `cwd`, `env`, `stdin` |
| `shell`, `python` | `source`, optional `forked` |
| `javascript` | `source` |
| `cell_close` | None. Ends the interpreter |

The options are those of `exec_many`. A step cannot use the result of an earlier step directly, so pass data through a file. The whole plan is checked first. If a step is invalid, nothing runs.

For other operations, `batch` sends a list of ordinary requests in one go. Each has its own timeout, and `atomic=True` makes the group undo itself on failure:

```python
replies = vm.batch([{"op": "write", "path": "a", "data": "1"}, {"op": "read", "path": "a"}])
print(replies[1]["stdout"])  # => 1
```

## Live interpreters

Starting an interpreter for every small step is slow and loses all state. A *cell* runs in an interpreter that stays alive, as in a notebook:

<!-- vm: "python", memory=256 -->
<!-- needs: python -->
```python
vm.python("import json\nprices = {'apple': 3, 'pear': 4}")
print(vm.python("print(sum(prices.values()))")["stdout"])  # => 7
```

`shell`, `python` and `javascript` work the same way. A VM has one interpreter at a time. Call `cell_close()` before you switch to another language. Python and Node have to be in the image, see [developer images](images.md#developer-images).

```python
vm.shell("cd /tmp; count=41")
print(vm.shell('echo "$count in $(pwd)"')["stdout"])  # => 41 in /tmp
```

If a cell times out, its interpreter ends and the next cell starts a new one.

### Run a cell without keeping its state

With `forked=True`, the cell runs in a copy of the interpreter. It can use everything you prepared, but its variables disappear afterwards:

```python
vm.shell("x=41")
copy = vm.shell('x=$((x+1)); echo "$x" > answer', forked=True)

print(vm.shell('echo "$x"')["stdout"])  # => 41
print(vm.read("answer"))  # => 42
```

Files are not part of the copy, as the second line shows. To undo those as well, use a [trial](rollback.md#trials). `forked` is available for the shell and for Python programs with a single thread, not for JavaScript. The copy belongs to the same trust domain as the interpreter.

## Commands in parallel

`parallel` runs commands as [jobs](processes.md#background-jobs) next to each other in one VM and returns the results in order:

```python
results = vm.parallel(["echo a", "echo b", "echo c"], concurrency=3)
print([r["stdout"].strip() for r in results])  # => ['a', 'b', 'c']
```

They share the same files. If the commands must not see each other's changes, use [rollouts](forks.md#rollouts), which give each one a VM of its own.

## From the command line

`./bloodbox run` starts a VM, runs one command, shows its output while it arrives and exits with its status:

<!-- run: 3 -->
```sh
./bloodbox run --memory 128 --env COUNT=3 alpine 'seq 1 "$COUNT"'
```

Use `--` to run a program without a shell, and `-i` to pass your standard input to it:

<!-- run: HELLO -->
```sh
echo hello | ./bloodbox run -i alpine -- tr a-z A-Z
```

`--patch FILE` writes the changes in `/workspace` as a Git patch, and `--save NAME` keeps the VM as a [snapshot](snapshots.md). The [CLI reference](cli.md#run) lists all options.

<!-- nav -->

---

← [Virtual machines](vms.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Files and edits](files.md) →

<!-- /nav -->
