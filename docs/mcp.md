# Connect an agent with MCP

<!-- toc -->
- [Set up a client](#set-up-a-client)
- [Choose the tools](#choose-the-tools)
- [Start with a project](#start-with-a-project)
- [Get the changes back](#get-the-changes-back)
- [Let the model fork its VM](#let-the-model-fork-its-vm)
- [Use a full operating system](#use-a-full-operating-system)
- [Cancel a call](#cancel-a-call)
- [Test the server by hand](#test-the-server-by-hand)
<!-- /toc -->

Bloodbox includes a server for the [Model Context Protocol](https://modelcontextprotocol.io/). Any client that supports MCP can give its model a VM: it reads and writes files, runs commands and undoes its mistakes, all without touching your computer.

The server needs Linux.

## Set up a client

Add this to the configuration of your MCP client. Use the absolute path of your checkout:

```json
{
  "mcpServers": {
    "bloodbox": {
      "command": "/absolute/path/to/bloodbox",
      "args": ["mcp", "alpine", "--tools", "read,write,exec,patch,trial"]
    }
  }
}
```

The client starts one VM per session and ends it with the session. You choose the image, memory and network. The model cannot change them.

Options for the VM come before the image:

```sh
./bloodbox mcp --memory 1024 --allow registry.npmjs.org node --tools read,write,exec
```

## Choose the tools

Without `--tools`, the model gets all 41. Each description takes up part of its context, so offer only what the task needs:

| Task | Tools |
| --- | --- |
| Read a prepared project | `read,read_many,find,search` |
| Fix bugs and run tests | `read,write,read_many,exec,exec_many,search,patch,trial` |
| Few, large requests | `run_steps,write,read,exec` |
| Try alternatives in one VM | `read,write,exec,savepoint,rollback,release` |

| Group | Tools |
| --- | --- |
| Run | `exec`, `exec_many`, `run_steps`, `trial`, `shell`, `python`, `javascript`, `cell_close` |
| Look | `read`, `read_many`, `original`, `find`, `search`, `changes` |
| Change | `write`, `edit`, `patch`, `apply` |
| Undo | `mark`, `rewind`, `unmark`, `savepoint`, `rollback`, `release` |
| Jobs | `job_start`, `jobs`, `job_poll`, `job_pause`, `job_resume`, `job_stop`, `wait_port` |
| Processes | `process_start`, `processes`, `process_io`, `process_signal`, `process_close` |
| Connections inside the guest | `connect`, `connections`, `stream`, `disconnect`, `tcp` |

An unknown or repeated name stops the server before the VM boots. `run_steps` only runs steps whose tools are also on the list, and always undoes a failed group. Offer the three savepoint tools together.

> [!IMPORTANT]
> The list controls which tools exist, not what they can do. `exec`, the interpreters, jobs, `trial` and the `check` of `patch` and `apply` run any command in the guest. To let a model only read, leave all of them out. Files in the VM can contain secrets as well.

## Start with a project

Put your code in the VM before the model starts. Either [pack a repository](images.md#bring-your-project), or prepare a [snapshot](snapshots.md) with installed dependencies and pass its name after the image:

```sh
./bloodbox snapshot create alpine prepared --setup 'echo "# Demo" > README.md'
./bloodbox mcp alpine prepared --tools read,find,search
```

## Get the changes back

With `--patch`, the server writes the changes of the session as a Git patch when it ends, also after a disconnect or SIGTERM:

```sh
./bloodbox mcp --workspace demo --patch agent.patch alpine
```

The file must not exist yet. Review it, then use `git apply`. If a client kills the server outright, there is no patch.

## Let the model fork its VM

With `--forks 4`, the model can copy its own machine up to four times, try a different fix in each copy and continue with the best one:

```sh
./bloodbox mcp --forks 4 alpine
```

This adds four tools, and a `vm` argument to all others:

| Tool | Effect |
| --- | --- |
| `fork` | Copy a VM, or make `count` copies at once. Returns their numbers |
| `forks` | List the VMs and the limit |
| `adopt_fork` | Make a copy the main VM and discard the old one |
| `close_fork` | Discard a copy |

Calls to different VMs run at the same time. Tool selection, network rules and host limits apply to every copy. The limit can be up to 64. Copies use memory for what they change, so choose it to fit your host.

## Use a full operating system

A [system](systems.md) with the guest service can be used in the same way:

```sh
./bloodbox system mcp ubuntu-root --cpus 2 --console hvc0 \
  --tools read,write,exec,mark,rewind,unmark
```

The first call waits until the system has started, for up to 180 seconds. `--boot-timeout-ms` changes this, up to 600,000. If the start fails, check the disk and start the session again. The model works as the unprivileged service user and never gets the console. `changes` and `original` are not available.

## Cancel a call

When the client cancels a call, the guest ends that command and all its children, and the VM stays usable. The server also answers pings while a command runs. In a guest with a distribution kernel and in full systems, a cancelled command continues until its timeout.

## Test the server by hand

The server reads one JSON message per line. This session writes a file, changes it in a trial and reads it again:

<!-- run: "id":4 -->
```sh
./bloodbox mcp alpine <<'JSON'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"write","arguments":{"path":"value","data":"base"}}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"trial","arguments":{"cmd":"printf candidate >value && cat value"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read","arguments":{"path":"value"}}}
JSON
```

The last answer is `base`, because the trial undid its change. A real client waits for the answer to `initialize` before it continues. The server implements the tools part of the [2025-11-25 protocol](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). `tools/list` returns the exact schemas, and their [source](../host/mcp.blood) is in the repository. Replies leave out empty fields to save context.

<!-- nav -->

---

← [Remembering slow commands](remember.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Python with asyncio](asyncio.md) →

<!-- /nav -->
