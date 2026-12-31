# JavaScript and TypeScript

<!-- toc -->
- [Start a VM](#start-a-vm)
- [Names](#names)
- [Files and groups](#files-and-groups)
- [Servers](#servers)
- [Undo](#undo)
- [Cancel a call](#cancel-a-call)
- [Shared memory and templates](#shared-memory-and-templates)
  - [Templates](#templates)
  - [Sessions](#sessions)
  - [Train a template](#train-a-template)
- [Large files](#large-files)
- [Faster small calls](#faster-small-calls)
- [What only Python has](#what-only-python-has)
<!-- /toc -->

The JavaScript client works with Node and Bun, has no dependencies and comes with [TypeScript declarations](../sdk/bloodbox.d.mts). It offers the same VMs as Python, with a few differences that this page lists.

## Start a VM

```js
import { Box } from "./sdk/bloodbox.mjs"

const vm = await Box.open("alpine")
try {
  await vm.write("greeting", "hello")
  const result = await vm.exec("cat greeting")
  console.log(result.stdout)  // => hello
} finally {
  await vm.close()
}
```

From another project, [install the client](installation.md#install-the-clients) and import it from `"bloodbox"`. With TypeScript or a recent runtime, `await using vm = await Box.open("alpine")` closes the VM for you. The other examples on this page use `vm` for an open `Box`.

## Names

Methods and constructor options use camel case. Options of a call and fields of a reply keep the names of the [protocol](protocol.md):

```js
const result = await vm.exec("sleep 5", {timeout_ms: 200})
console.log(result.ok, result.timed_out)  // => false true
```

| Python | JavaScript |
| --- | --- |
| `Box("node", memory=512, allow_hosts=[...])` | `Box.open("node", {memory: 512, allowHosts: [...]})` |
| `vm.exec_many`, `vm.run_steps` | `vm.execMany`, `vm.runSteps` |
| `vm.exec_bytes(...)` | `vm.execBytes(...)`, returns `Uint8Array` |
| `vm.start_job`, `vm.popen`, `vm.attach_process` | `vm.startJob`, `vm.popen`, `vm.attachProcess` |
| `vm.create_savepoint()` | `vm.createSavepoint()` |
| `vm.open_artifact`, `vm.put_artifact` | `vm.openArtifact`, and pass the result to `vm.put` |

A command that fails is a normal result. `checked` and the file methods throw a `ToolError` with `op` and `result`.

## Files and groups

```js
await vm.writeMany({"a.txt": "1", "b.txt": "2"})
const group = await vm.execMany(["cat a.txt", ["printf", "%s", "done"]])
console.log(group.results.map(r => r.stdout).join())  // => 1,done

const bytes = Buffer.from([0, 255, 13, 10])
const copied = await vm.execBytes(["cat"], {stdin: bytes})
console.log(Buffer.compare(bytes, copied.stdout))  // => 0
```

## Servers

`http` returns a standard `Response`:

<!-- needs: node -->
<!-- vm: "node", {memory: 256} -->
```js
await vm.write("server.js", `
  require("http").createServer((req, res) => res.end("hello")).listen(8080, "127.0.0.1")`)
const job = await vm.startJob(["node", "server.js"])
await vm.waitPort(8080)
const response = await vm.http(8080, "/")
console.log(await response.text())  // => hello
await job.stop()
```

## Undo

```js
await vm.write("data", "important")
const result = await vm.trial("rm data; ls | wc -l")
console.log(result.ok, await vm.read("data"))  // => true important

const ticket = await vm.createSavepoint()
await vm.write("data", "changed")
await vm.rollback(ticket)
console.log(await vm.read("data"))  // => important
```

`patch`, `apply`, `mark` and `rewind` work [as in Python](rollback.md). There is no equivalent of a `with` block for an attempt. Use tickets.

## Cancel a call

Every call accepts an `AbortSignal`. Aborting a call that is already running ends the VM, because its state would be unknown. For a normal time limit, use `timeout_ms`.

## Shared memory and templates

The base client talks to the VM over pipes and needs nothing else. An optional native module makes calls faster and adds templates:

```sh
make node-templates
```

`make` builds it automatically if it finds the headers of Node. If they are in an unusual place, set `NODE_INCLUDE` to the directory with `node_api.h`. The module works with Node and Bun.

Then open a VM with `transport: "shared"`:

<!-- needs: templates -->
<!-- vm: "alpine", {transport: "shared"} -->
```js
console.log(vm.transport)  // => shared
```

Replies are copied out of the shared memory, so you can keep them. `batch` sends up to 128 requests in one exchange and splits larger lists.

### Templates

<!-- needs: templates -->
<!-- vm: "alpine", {checkpoints: true} -->
```js
await vm.write("status", "ready")
const template = await vm.template()
try {
  const child = await template.branch()
  try { console.log(await child.read("status")) }  // prints ready
  finally { await child.close() }
} finally { template.close() }
```

`await vm.fork()` makes a single copy. Close each copy yourself. `storage: "memory"` and `storage: "file"` choose [where a template lives](forks.md#templates). File storage works on Linux without the module, and it is the only choice on macOS. `seedable: true` with `await vm.sealTemplate()` [seals a large VM](forks.md#seal-a-large-vm-without-a-copy).

### Sessions

A session pool hands out prepared VMs and resets each after use. It keeps working after its template and the original VM have closed:

<!-- needs: templates -->
```js
import { Box } from "./sdk/bloodbox.mjs"

const source = await Box.open("alpine", {checkpoints: true})
let pool
try {
  await source.write("answer", "6")
  const template = await source.template()
  try { pool = await template.sessions({size: 2, probe: "test -s answer"}) }
  finally { template.close() }
} finally { await source.close() }

try {
  const answers = await Promise.all([7, 8, 9].map(n => pool.run(async vm => {
    const base = Number(await vm.read("answer"))
    await vm.write("answer", String(base * n))
    return vm.read("answer")
  }, {timeout_ms: 5000})))
  console.log(answers.join())  // => 42,48,54
} finally { await pool.close() }
```

`timeout_ms` limits the wait for a free VM. A `signal` cancels a waiting or running checkout, and a VM that was in use is discarded. Your callback may still finish its other work. To hold one longer, use `const session = await pool.acquire()`, work with `session.vm`, and end with `close()` to return it or `discard()` to drop it.

### Train a template

`trained` runs a callback once in a discarded copy and learns [which memory it needs](performance.md#prepare-the-first-command). The result is a new template with the original state:

<!-- needs: templates -->
<!-- vm: "alpine", {transport: "shared"} -->
```js
await vm.write("status", "clean\n")
const template = await vm.template()
const trained = await template.trained(async trial => {
  await trial.write("status", "probe\n")
  return trial.exec("grep -q probe status")
})
template.close()

const branch = await trained.branch()
console.log(await branch.read("status"))  // => clean
await branch.close()
trained.close()
```

Throw, or return `false` or a failed result, to reject the training. `{precise: false}` as the second argument tracks more coarsely and costs less.

## Large files

With the native module, `put`, `get` and `openArtifact` transfer large files. An artifact stays valid after its VM has closed:

<!-- needs: templates -->
<!-- vm: "alpine", {memory: 192} -->
```js
await vm.put("payload", Buffer.alloc(1_000_000, 37))
const artifact = await vm.openArtifact("payload")
const target = await Box.open("ubuntu", {memory: 192})
try {
  const sent = await target.put("input", artifact)
  console.log(sent.size_bytes, artifact.size)  // => 1000000 1000000
} finally {
  artifact.close()
  await target.close()
}
```

`artifact.read({offset, length})` returns a part. `for await (const chunk of artifact)` goes through it in steps of 1 MiB, and `artifact.chunks({chunkSize})` in steps of up to 16 MiB. `put` copies a buffer before it returns control, so you can change yours afterwards.

## Faster small calls

With shared memory, `spinUs` lets the client wait actively for up to 128 µs before it goes to sleep, and `burstUs` does the same [in the guest](performance.md#many-small-calls):

```text
await Box.open("alpine", {transport: "shared", spinUs: 128, burstUs: 64})
```

Active waiting blocks the JavaScript thread for that time, so the default is zero. Measure with the [JavaScript benchmark](../bench/js_channel.mjs).

## What only Python has

Rollouts, single-use pools, language servers, patch export, the Docker helpers, clusters and `keep_running` are only in the Python client. `System` is available in both.

<!-- nav -->

---

← [Python with asyncio](asyncio.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [JSON Lines protocol](protocol.md) →

<!-- /nav -->
