# Language servers

<!-- toc -->
- [Get diagnostics](#get-diagnostics)
- [Try a fix in a fork](#try-a-fix-in-a-fork)
- [What you can ask](#what-you-can-ask)
- [Shutdown and limits](#shutdown-and-limits)
<!-- /toc -->

A language server gives an agent what an editor gives you: type errors, definitions, references and completions. It runs inside the VM, next to the project, and Bloodbox includes a client for it. Because the server is a normal guest process, its warm index is part of every fork.

This page needs Linux and Python. The examples use the TypeScript image from `make build/typescript.sqfs`.

## Get diagnostics

<!-- needs: typescript -->
<!-- vm: "typescript", memory=768 -->
```python
vm.write("index.ts", 'const answer: number = "wrong"\n')

with vm.lsp(["tsc", "--lsp", "--stdio"]) as server:
    server.open_document("index.ts", "typescript")
    print(server.diagnostics("index.ts")["items"][0]["code"])  # => 2322

    server.change_document("index.ts", "const answer: number = 42\n", version=2)
    print(server.diagnostics("index.ts")["items"])  # => []
```

`change_document` changes the text in the server, not the file. Write the file yourself when you are happy with it.

## Try a fix in a fork

The server and its state are copied with the machine. This compares a fix with the original without a second start:

<!-- needs: typescript -->
<!-- vm: "typescript", memory=768 -->
```python
vm.write("index.ts", 'const answer: number = "wrong"\n')

with vm.lsp(["tsc", "--lsp", "--stdio"]) as server:
    server.open_document("index.ts", "typescript")
    server.diagnostics("index.ts")

    with vm.fork() as branch, branch.attach_lsp(server.id) as other:
        other.change_document("index.ts", "const answer: number = 42\n", version=2)
        print(len(other.diagnostics("index.ts")["items"]))  # => 0

    print(len(server.diagnostics("index.ts")["items"]))  # => 1
```

`attach_lsp` connects to a server that is already initialized. If you started it with `cwd`, pass the same one.

## What you can ask

| Method | Returns |
| --- | --- |
| `diagnostics(path)` | Errors and warnings. The server must support pull diagnostics |
| `hover`, `definition`, `references`, `completion` | Information about a position |
| `symbols` | The symbols of a document |
| `open_document`, `change_document`, `close_document` | Manage the open text |
| `request`, `notify`, `wait_for` | Any other message of the protocol |

Positions follow the protocol: lines start at zero, and columns count UTF-16 units. An emoji therefore takes two.

## Shutdown and limits

`shutdown()` ends the server politely and returns its real exit status. `close()`, which the `with` block uses, ends the process tree.

The server has 30 seconds to initialize and 8 MiB for its messages by default. If a message is broken or a call times out halfway, that server is closed, because the two sides could disagree about where the next message starts. Changes to the workspace that a server asks for are declined.

Messages that your program has received are not part of a snapshot. The [language benchmark](../bench/language.py) has a complete example with Go and TypeScript.

<!-- nav -->

---

← [Network access](network.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Undoing changes](rollback.md) →

<!-- /nav -->
