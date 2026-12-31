# Documentation

Bloodbox starts small Linux virtual machines, runs commands in them and copies them while they run. New here? [Install it](installation.md), then follow the [quickstart](quickstart.md).

All Python and JavaScript examples in these pages run in the tests, against real VMs. A comment such as `# => 42` shows the output they are checked for.

**Popular:** [connect an agent](mcp.md) · [undo changes](rollback.md) · [fork a VM](forks.md) · [install packages in a guest](network.md) · [cookbook](cookbook.md) · [troubleshooting](troubleshooting.md)

<!-- index -->

### Getting started

- **[Installation](installation.md)**: build Bloodbox on Linux or macOS
- **[Quickstart](quickstart.md)**: start a VM, run commands, fork a running machine

### Using a VM

- **[Virtual machines](vms.md)**: create, size, limit and inspect virtual machines
- **[Running commands](commands.md)**: output, timeouts, groups of commands and live interpreters
- **[Files and edits](files.md)**: read, edit, search, export changes and move large files
- **[Processes and servers](processes.md)**: background jobs, pipes, terminals and servers
- **[Network access](network.md)**: let a guest reach the hosts you name, and nothing else
- **[Language servers](language-servers.md)**: diagnostics and code navigation inside the VM

### Copies and time travel

- **[Undoing changes](rollback.md)**: trials, attempts, marks and nested savepoints
- **[Forks and templates](forks.md)**: copy a running VM, score candidates, pools and sessions
- **[Snapshots](snapshots.md)**: save a machine to disk and continue later
- **[Remembering slow commands](remember.md)**: skip an install or build that already ran

### Agents and clients

- **[Connect an agent with MCP](mcp.md)**: give a model its own VM through the Model Context Protocol
- **[Python with asyncio](asyncio.md)**: many VMs in one asynchronous Python program
- **[JavaScript and TypeScript](javascript.md)**: Node, Bun and TypeScript
- **[JSON Lines protocol](protocol.md)**: use Bloodbox from any other language

### Images and machines

- **[Images and projects](images.md)**: developer images, your own images and your project
- **[Volumes and disks](disks.md)**: data volumes and raw disks
- **[Docker in a VM](docker.md)**: a Docker engine inside a VM
- **[Linked VMs and clusters](clusters.md)**: connect VMs and copy the whole group
- **[Full operating systems](systems.md)**: boot a complete Linux with systemd
- **[Cloud disks on Linux](cloud.md)**: official Debian and Ubuntu cloud images

### In practice

- **[Cookbook](cookbook.md)**: complete solutions for common jobs
- **[Performance](performance.md)**: how to structure work, and what the tuning options do
- **[Troubleshooting](troubleshooting.md)**: error messages and what to do about them

### Reference

- **[Command line reference](cli.md)**: all commands and options
- **[Python API reference](api.md)**: all classes and methods of the Python client

### Internals

- **[How Bloodbox executes a tool](design.md)**: how a VM, its memory and its checkpoints work
- **[Bloodbox engineering report](status.md)**: measurements, test results and limits
- **[Verification on real machines](testing.md)**: run the tests and reproduce the workloads

<!-- /index -->

## Conventions

- Examples with `vm` and no `with` line run in an open `Box`, as in the [quickstart](quickstart.md#start-a-vm-from-python).
- Pages describe Linux. They say where macOS differs, and the [macOS guide](../macos/README.md) has the details.
- Pages follow the `main` branch. For a release, read the documentation at [its tag](https://github.com/mako-code/bloodbox/tags).

Something wrong or missing? [Open an issue](https://github.com/mako-code/bloodbox/issues) or send a correction, [as described here](../CONTRIBUTING.md).
