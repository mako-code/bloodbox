# Remembering slow commands

<!-- toc -->
- [Remember a command](#remember-a-command)
- [When a result is reused](#when-a-result-is-reused)
- [When not to use it](#when-not-to-use-it)
- [Storage](#storage)
- [Limits](#limits)
<!-- /toc -->

Agents and test runs often start many VMs with the same first steps: write a manifest, install packages, build. Bloodbox can keep the machine as it was after a slow command. The next VM that arrives at the same command by the same steps continues from there.

## Remember a command

Turn it on for the VM, then mark the commands that are worth keeping:

<!-- needs: node link network -->
```python
from bloodbox import Box

with Box("node", memory=1024, allow_hosts=["registry.npmjs.org"], remember=True) as vm:
    vm.write("package.json", '{"dependencies": {"is-odd": "3.0.1"}}')
    result = vm.exec("npm install", remember=True, timeout_ms=110000)
    print(result["remembered"])  # True from the second run on
```

You get the saved output, and the VM is in the state after the command: installed files, warm caches, everything. In a [test](status.md#remembered-commands), an `npm install` of Vitest and TypeScript took 11.6 seconds the first time and 37 ms after that.

In JavaScript, use `Box.open("node", {remember: true})` and `vm.exec(command, {remember: true})`.

## When a result is reused

The result belongs to the complete history of the VM: its configuration and every request that can change it, with all inputs, in order. A different file, variable or command runs the command again. So does a changed image or kernel. Reading files does not count.

Some things cannot be repeated exactly. After one of these, the VM keeps working but remembers nothing more: a command that ran out of time, a rewind or restore, a live process, an upload stream or a connection to a server in the guest.

Only commands that succeed and take at least one second are kept.

## When not to use it

> [!IMPORTANT]
> Mark a command only if an earlier result is as good as a new one.

- **Fresh data.** The network, the time and random numbers are not part of the history. A remembered `npm install` returns the packages of that day. Pin your versions.
- **Effects outside the VM.** They do not happen again. Never mark a command that publishes, deploys or sends something.
- **Secrets.** The saved memory can contain variables, files and output of all earlier steps. The files are private to your user, like every snapshot.

## Storage

Results are in `state/.step.*`, at most 8 GiB. `remember=4096` sets another limit in MiB. If the limit is exceeded, the least recently used results are removed when a new VM starts. They belong to the current boot of the host. Delete the files to forget everything.

## Limits

The option needs Linux and a new VM, without a snapshot, volume, private link or Docker. `exec_bytes` cannot remember. Use `exec` with `base64=True` for binary output.

<!-- nav -->

---

← [Snapshots](snapshots.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Connect an agent with MCP](mcp.md) →

<!-- /nav -->
