# JSON Lines protocol

<!-- toc -->
- [A session](#a-session)
- [Requests](#requests)
- [Replies](#replies)
- [Transports](#transports)
<!-- /toc -->

Python and JavaScript have ready-made clients. From any other language, start `./bloodbox serve IMAGE` as a child process and exchange one JSON object per line.

## A session

<!-- run: "ready" -->
```sh
./bloodbox serve alpine <<'JSON'
{"op":"exec","argv":["printf","%s","ready"]}
{"op":"exec","cmd":"echo diagnostic >&2 && exit 7","limit":1024,"capture":"tail"}
{"op":"write","path":"note","data":"hello"}
{"op":"read","path":"note","offset":1,"limit":3}
{"op":"search","query":"hello","glob":"*"}
JSON
```

Each request gets exactly one reply, in the same order. The VM starts with the process and ends when its input closes. To open a snapshot, add its name after the image. `--memory`, `--cpus`, `--workspace`, `--volume` and `--kernel` go before it.

## Requests

`op` names the operation. The other fields are the arguments of the Python method with the same name, so the guides apply here as well:

| Python | Request |
| --- | --- |
| `vm.exec("make", timeout_ms=60000)` | `{"op":"exec","cmd":"make","timeout_ms":60000}` |
| `vm.exec(["ls", "-l"])` | `{"op":"exec","argv":["ls","-l"]}` |
| `vm.read("a.txt")` | `{"op":"read","path":"a.txt"}` |
| `vm.mark()` | `{"op":"mark"}` |
| `vm.metrics()` | `{"op":"metrics"}` |

A line can be up to 1 MiB and has to be valid UTF-8. These fields are common to most operations:

| Field | Default | Range |
| --- | --- | --- |
| `timeout_ms` | 10,000 | 1 to 120,000 |
| `limit` | 16,384 | 1 to 262,144 bytes per stream |
| `capture` | `head` | `head`, `tail`, `head_tail` |

For binary data, send `base64: true` with an encoded `data`, or `stdin_base64: true` with an encoded `stdin`. `base64: true` on a command returns encoded output.

In Python, `vm.call(op, **fields)` sends such a request, and `vm.checked(op, **fields)` raises an error if `ok` is false. JavaScript has the same two methods.

## Replies

A reply has at least `ok` and `code`. The table in [running commands](commands.md#what-a-result-contains) describes the usual fields. A failed operation also has `error`.

If the process ends before a reply arrives, the result is unknown. Do not repeat a request with side effects until you have checked its state.

## Transports

`serve` uses pipes. On Linux, the Python client uses shared memory between your program and the VM process instead, which is faster, and falls back to pipes. `transport="pipe"` or `transport="shared"` selects one. Both behave the same. The guest has no access to this memory.

Anyone who can write to the process controls the VM. Keep its input and output private to your program.

<!-- nav -->

---

← [JavaScript and TypeScript](javascript.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Images and projects](images.md) →

<!-- /nav -->
