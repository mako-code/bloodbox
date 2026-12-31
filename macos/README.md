# Bloodbox on Apple silicon

> [!WARNING]
> **Experimental.** The native port has no independent security audit. Use trusted images, keep local checkpoints private and isolate different tenants on separate hosts. The [Linux and Mac profiles](../docs/status.md) have different feature sets.

Run Linux arm64 guests directly on Hypervisor.framework. The native VMM is written in C. Commands run inside a guest. A failed launch returns an error.

The first public prerelease is **v0.1.0**. Earlier benchmark tables use independent development build numbers. Check `info` for the capabilities of a restored VM, since each checkpoint carries its original guest agent.

[Setup](#setup) · [Protocol](#interface) · [Isolation](#isolation) · [Limitations](#limitations) · [M5 Max results](bench/results/README.md)

## Setup

Run these commands from `macos/`. You need macOS 15 or later, Xcode Command Line Tools and Homebrew `llvm` and `lld`. Native testing used macOS 27.3 on an M5 Max.

    make setup     # fetch + verify sources, build kernel, VMM, images and snapshots
    make test      # end-to-end tests on real VMs
    make bench

    build/bloodbox run alpine 'uname -a; id'
    build/bloodbox run --snapshot ubuntu 'cat /etc/os-release'
    echo '{"op":"exec","cmd":"printf ready","timeout_ms":10000,"limit":16384}' | build/bloodbox serve alpine

Everything stays in `.cache/` (downloads, build trees) and `build/` (binary, kernel, images).
`BLOODBOX_HOME` points the binary at another `build/`-like directory. The binary is ad-hoc signed with
`com.apple.security.hypervisor`, the entitlement Hypervisor.framework requires; no Apple ID is involved.
Import any other aarch64 root filesystem with `scripts/build-image.sh NAME rootfs.tar.gz [SIZE]`.

### Images with toolchains

    make dev-images                 # python, node and gcc: 0.7 GB of downloads, 2 GB on disk
    scripts/setup-dev.sh python     # only one of them

These are the arm64 variants of the Docker Official Images, fetched anonymously from their registry by `scripts/oci.py`; no container engine is involved. `scripts/oci-images.txt` pins
each by the SHA-256 of its manifest, which covers the configuration and every layer. Each download is checked against it, each unpacked layer against the configuration, and later runs work
from the cache without network. The pins fix the content; the publisher's signatures are not checked. The layers are merged into one archive as text and data only, which the builder VM
unpacks: nothing from an image runs on the host. Device files and extended attributes are left out. To pin another image, add a line with the digest of its linux/arm64 manifest.
`oci.py archive NAME OUT.tar` writes the unchanged image as an OCI archive for other tools. `tests/test_oci.py` covers merging, unsafe paths and wrong checksums.

### The Docker profile

    make docker                          # or, with further images for the engine: scripts/setup-docker.sh python gcc
    build/bloodbox run --docker --snapshot docker 'docker run --rm alpine uname -a'
    echo '{"op":"exec","cmd":"docker build -q -t app ."}' | build/bloodbox serve --docker --checkpoints docker

A Docker engine and its containers inside a VM, for Linux/arm64 images. See [Docker in a VM](#docker-in-a-vm). It is separate from everything else: `make setup` builds nothing of it, and it has a kernel (`build/Image.docker`) and an image
(`build/images/docker.img`) of its own. The engine is the Docker Official Image `docker:29.10.2-dind`, pinned like the others: 112 MB of downloads with the first image for it, Alpine. The kernel is built, and both binaries are signed, by the same steps as before;
nothing is installed on the Mac, and no Docker of the Mac is used. `make test-docker` runs its tests.

## Interface

`run [options] IMAGE 'script'` forwards stdout, stderr and the exit code. Output is delivered when the
script ends, not streamed. 124 = timed out, 128+N = killed by signal N, 125 = bloodbox itself failed.

`serve [options] IMAGE` reads one JSON object per line and answers each with one line, in order.
The VM and `/workspace` live until stdin closes. An optional `id` (string or integer) is echoed.

| op | request fields | response fields besides `ok` |
|---|---|---|
| `exec` | `cmd` or `argv`, `cwd`, `env`, `stdin`, `stdin_base64`, `base64`, `timeout_ms` (30000), `limit` bytes per stream (65536, max 8 MiB), `capture` | `code stdout stderr timed_out stdout_truncated stderr_truncated`, more with `capture` |
| `exec_many` | `commands` (1-128), `stop_on_error` (true), `atomic` (true), `dry_run`, `timeout_ms` (10000), `limit` (16384), `capture`, `base64` | see below |
| `run_steps` | `steps` (1-128), and the options of `exec_many` | see below |
| `read` | `path`, `offset`, `limit` (1 MiB, max 16 MiB), `encoding` | `content size truncated`, `lossy` if not UTF-8 |
| `write` | `path`, `content` (or `data`), `append`, `encoding` | `bytes`; parent directories are created |
| `read_many` | `paths` (1-128), `limit` per file (16384), `base64` | `files`: per path `stdout size truncated`, or `error errno` |
| `edit` | `path`, `old`, `new` (or `data`), `all` | `replacements`; refuses missing or ambiguous `old` and reports `matches` |
| `process_start` | `process` (an id you choose), `cmd` or `argv`, `cwd`, `env`, `slot` (0) | the state, see live processes |
| `process_io` | `process`, `stdin`, `stdin_base64`, `base64`, `wait_ms` (25), `limit` per stream (65536, max 256 KiB), `max_bytes`, `shutdown`, `readline` | the state, `input_bytes stdout stdout_bytes stderr stderr_bytes`, `output_pending` |
| `process_signal` | `process`, `action`, `timeout_ms` (5000) | the state |
| `process_close` | `process` | |
| `job_start` | `slot` (1), `cmd` or `argv`, `cwd`, `env`, `stdin`, `stdin_base64`, `base64` | `slot running paused pid`, see background jobs |
| `job_poll` | `slot`, `wait_ms` (0, max 120000), `limit` per stream (16384), `base64` | `slot running paused`, `pid` or `code`, `timed_out`, and per stream `stdout stdout_bytes stdout_total_bytes stdout_truncated` |
| `job_stop` | `slot`, `limit`, `base64` | the same, for the last time |
| `job_pause`, `job_resume` | `slot`, pause also `timeout_ms` (5000) | `slot running paused pid` |
| `jobs` | | `jobs`: per job `slot running paused`, `pid` or `code`, `stdout_bytes stderr_bytes` so far |
| `advance` | `timeout_ms` (1-120000) | replies after that time in the guest |
| `processes` | | `processes`: per slot in use the state and `stdin_bytes stdout_bytes stderr_bytes` so far |
| `shell`, `python`, `javascript` | `source`, `forked` (false, not for `javascript`), `timeout_ms` (30000), `limit` (65536), `capture`, `base64` | those of `exec` with `capture`, and `running`; see cells |
| `cell_close` | | `running` (false) |
| `term_open` | `cmd` or `argv`, `cwd`, `env`, `rows`, `cols`, and what `term_io` takes | `code running input_bytes stdout stdout_bytes stderr`, see the terminal |
| `term_io` | `stdin`, `stdin_base64`, `base64`, `rows`, `cols`, `wait_ms` (25), `limit` (16384, max 256 KiB) | the same |
| `term_close` | | the same, `running` is false |
| `wait_port` | `port`, `timeout_ms` (5000) | `code timed_out`, see loopback |
| `tcp` | `port`, `stdin`, `stdin_base64`, `base64`, `limit` (16384, max 256 KiB), `timeout_ms` (10000) | `code timed_out input_bytes stdout stdout_bytes stdout_truncated stderr` |
| `connect` | `connection` (an id you choose), `port`, `timeout_ms` (5000) | `code timed_out running` |
| `stream` | `connection`, `stdin`, `stdin_base64`, `base64`, `limit` (16384, max 256 KiB), `wait_ms` (25), `receive` (true), `shutdown` (false) | `code running input_bytes stdout stdout_bytes stderr read_eof write_closed` |
| `disconnect` | `connection` | `running` (false) |
| `connections` | | `connections`: each with `connection port sent received read_eof write_closed` |
| `trial` | `language` (`exec`, `shell`, `python`, `javascript`), `to_mark` (false), and what `exec` takes, or `source`, `timeout_ms`, `limit`, `capture`, `base64` | those of the op, and `rewind_us` |
| `mark`, `rewind`, `unmark` | `name` (optional) | `rewind`: `elapsed_us` |
| `savepoint` | | `ticket savepoint_depth` |
| `rollback`, `release` | `ticket` | `ticket savepoint_depth`, `rollback` also `rewind_us` |
| `template` | | `fd_count`; the files go to a socket, see templates |
| `snapshot`, `restore`, `delete` | `name` | |
| `trim` | | drops the guest page cache so that free memory returns to macOS |
| `ping`, `info` | | `info`: timings, memory, guest facts; `savepoint_memory_bytes`: RAM that all levels together take, without some KiB for each; `savepoint_disk_bytes`, with levels: blocks that the present state does not need |

### exec

    {"op":"exec","argv":["cat"],"stdin":"AAE=","stdin_base64":true,"base64":true,"cwd":"subdir","env":{"VAR":"hello"}}

* Exactly one of `cmd` and `argv`. `cmd` runs as `/bin/sh -c cmd`. `argv` is executed directly, with no shell anywhere:
  `argv[0]` is searched in `PATH` (the one from `env`, if given) unless it contains a slash. 127 = not found, 126 = not executable.
* `cwd` is an existing directory relative to `/workspace`, confined like file paths. Otherwise the reply is `ok:false`.
* `env` adds to or replaces entries of the default environment, for this command only.
* `stdin` is text, or bytes with `stdin_base64:true`, up to 16 MiB. Without it, stdin is empty.
* `base64:true` returns both `stdout` and `stderr` as base64. Without it, bytes that are not UTF-8 become U+FFFD. `limit` counts raw bytes.
* **Nothing outlives a command.** When its main process exits or the timeout strikes, the agent kills everything that the command
  started and reaps until the kernel reports nothing left; only then does it reply. That covers `&` jobs, `setsid`, daemons,
  stopped processes and fork loops. Files persist, processes do not. A server that several commands use is a live process, see below.
* `timeout_ms` is wall clock for the whole command, stdin included; clean-up follows it at once. If a process cannot be killed
  within 5 s the VM is powered off, and the host gives up on a silent guest 10 s after the timeout.
* A command inherits descriptors 0, 1 and 2 only.

### capture

`exec` and `exec_many` keep the first `limit` bytes of each stream. `capture` chooses which: `head`, `tail`, or `head_tail` for the first `limit / 2` (rounded down) and the rest from the end.
stdout and stderr are treated alike, and everything a command writes is read and counted, also after a timeout. Any other value is refused before anything runs.

With `capture`, also `head`, a reply of `exec` has in addition `elapsed_us`, `stdout_bytes` (kept), and for output that was cut `stdout_total_bytes` and with `head_tail` `stdout_split`,
the length of the first part; the same for stderr. All of these count bytes before base64 or the replacement of invalid UTF-8. Without `capture` the reply is what it was before.

Check `info.exec_capture` for the modes the active guest accepts. A checkpoint made with an older development agent may support only `head`. Check the list again after `restore` or `rewind`.

### exec_many

    {"op":"exec_many","commands":[{"cmd":"make"},{"argv":["cat"],"stdin":"YQ==","stdin_base64":true}],"atomic":true}

Runs the commands in order in one round trip. Each is a new process under the same rules as `exec`: exactly one of `cmd` and `argv`, optional `env`, `cwd`, `stdin`,
`stdin_base64`, no environment or processes left over from the step before.

* `stop_on_error` ends the group at the first nonzero status. `timeout_ms` (up to 120000) is for the whole group and always ends it.
* `atomic` (default) puts memory and disk back to before the group if any step fails or the time runs out. `dry_run` always does. Neither needs `--checkpoints`, and
  marks of the session are neither used nor counted. With `--disk` nothing can be undone, so such a request is refused before anything runs: pass `atomic:false`.
* The whole request is checked first. A mistake gives `ok:false` and `error` without `results`, and no command has run. Commands, environments and stdin are limited
  to 256 KiB together. A `cwd` that does not exist when its step starts is a failure of that step, with status 126.
* A failing command is a result, not an error: `ok:false`, `code` with the first nonzero status (124 when out of time), `timed_out`, and `results` for the steps that
  started, each with `ok code elapsed_us timed_out stdout stderr` and `stdout_bytes stdout_truncated` (the same for stderr).
* `limit` bytes are kept per stream, at most 262144 / steps - 40 (`stream_limit` in the reply). `capture` says which: `head`, `tail` or `head_tail`. Output that was cut has
  `stdout_total_bytes` and, for `head_tail`, `stdout_split`, the length of the first part.
* `rolled_back` says whether the state was put back, `mark_us` and `rewind_us` what that cost.

### run_steps

    {"op":"run_steps","steps":[{"op":"write","path":"a.sh","data":"echo hi"},{"op":"exec","cmd":"sh a.sh"},{"op":"read","path":"a.sh","offset":5}]}

`exec_many` for commands and files in any order, in one round trip. Options, deadline, limits, rollback, the check of everything before anything runs and the reply are the same. Each step names its `op`:

* `exec`: what a command of `exec_many` takes.
* `shell`, `python` with `source` and optional `forked`, `javascript` with `source`, and `cell_close`: see cells. Their results also have `running`.
* `write`: `path` and `data`, with `base64:true` if `data` is encoded. Replaces the file like the op of the same name.
* `read`: `path` and optional `offset`. `stdout` has the first `stream_limit` bytes from there, whatever `capture` says. `stdout_total_bytes`, only when cut, counts all that remains of the file from `offset` on.

Any other `op` or field, an absolute path or one with `..` makes the whole request invalid. A file step that fails has `code` 1 and the reason in `stderr`, like `bloodbox: a.sh: no such file or directory`, and counts like a failed command.
Top-level `base64` encodes the output of every step. Paths, data, commands, environments, stdin and sources are limited to 256 KiB together. `--checkpoints` is not needed.
A step that waits for a file on which a live process holds a lease ends with the deadline of the group. When `info.run_steps` is false, the guest refuses the entire group before any step runs.

### Cells

    {"op":"python","source":"import json\nrows = json.load(open('rows.json'))"}
    {"op":"python","source":"print(len(rows))"}

A cell runs in an interpreter that stays: variables, functions, imports and the working directory are there for the next one. The first cell starts it, `cell_close` ends it. A VM has at most one; as long as it lives, a cell
in another language is refused with an error and `running:true`, and nothing changes.

* `shell` is `/bin/sh` and sources each cell, `python` is `python3`, `javascript` is `node` and waits for the promise that a cell evaluates to. The programs come from the image: `make dev-images` has some with Python and Node. Without the program `code` is 127.
* The interpreter is an ordinary command of the guest, with the same user, environment and restrictions. stdin is empty. Fields of `exec` like `cwd`, `env` and `stdin` do not exist here, and a field that does not is an error.
* `ok` means, as with `exec`, that there was an answer: look at `code`. It is the status of the last command in a shell; 1 after an exception, or what `sys.exit` was given. `running` tells whether the interpreter goes on.
* `forked:true` evaluates the cell in a copy of the interpreter, which ends with it. It sees all variables and changes none; files do change. Everything it has started ends too, also what was detached. For Python only as long as it has a single thread, else `code` is 125 and nothing is evaluated.
* When `timeout_ms` is over, the interpreter and everything any of its cells have started are killed: `code` 124, `running:false`. This also holds for forked cells. Commands, live processes and files are not affected.
* A cell can end the interpreter, by `exit`, `exec`, `os._exit` or `process.exit`. `code` is then the exit status, or 125 with a message where that would be 0 although the cell did not finish. The next cell starts a new interpreter.
* A syntax error is a failed cell (`code` 1 in Python and JavaScript, 2 in a shell) and leaves the interpreter as it was. A shell reads line by line, so what stands before the error has been evaluated.
* If the interpreter has ended between two cells, for example killed by a command, the next cell is not evaluated and says so: `code` 125, `running:false`. This includes a shell that a trap ends, with whatever status, before it gets to the cell. Only the one after it starts with an empty state.
* A job that a cell leaves in the background goes on. What it prints appears with the output of a later cell.
* A source can have 1 MiB, or 256 KiB together with everything else in a `run_steps`. Shell sources must not contain NUL.
* Checkpoints, marks, templates and trials retain interpreter state. Every branch has its own copy. Check `info.resident_cells` before submitting a cell to a restored VM.

### The terminal

    {"op":"term_open","argv":["/bin/sh","-i"],"rows":40,"cols":120,"wait_ms":1000}
    {"op":"term_io","stdin":"make test\n","wait_ms":1000}
    {"op":"term_io","stdin":"\u0003"}
    {"op":"term_close"}

One command on a real pseudoterminal, for programs that want one: shells with job control, REPLs, debuggers, editors. It is a session of its own with the terminal as stdin, stdout, stderr and `/dev/tty`, and otherwise a command like any other,
with the same user, limits, environment and restrictions. `TERM` is `xterm-256color` unless `env` says otherwise.

* `term_open` takes exactly one of `cmd` and `argv`. `rows` and `cols` are both 1 to 65535, or both 0 or missing, which means 24 and 80 for `term_open` and "leave it" for `term_io`. A change is announced to the program with SIGWINCH.
* Both return as soon as there is output and all input has been taken, at the end of the command, when `limit` bytes are reached, or after `wait_ms` (0 to 120000). **This is how long to wait, not a time limit for the command**, which goes on. Input that nothing answers waits for all of it: send it with `wait_ms:0`.
* `stdout` is everything that the terminal shows, the echo of the input and stderr included. `stderr` is always empty. What does not fit into `limit` stays where it is for the next request. A terminal holds about 20 KiB of output, then the program waits, and about 14 KiB of input that the program has not read.
* `input_bytes` is how much of `stdin` the terminal has taken: send the rest again. A new terminal works line by line, turns `\n` into `\r\n`, echoes, and translates control characters: `\u0003` interrupts, `\u0004` is the end of input, `\u001a` stops. In this mode Linux drops what exceeds 4095 bytes in one line. `stty raw -echo` turns all that off.
* `running:false` comes with the exit status in `code` and the last of the output: nothing is left then, and the terminal is gone. Until all output is delivered `running` is true, also if the command has ended. A program that cannot be started gives 127 or 126 and says so on the terminal.
* When the command ends, and with `term_close`, everything that it has started is killed, also what was detached. Live processes and the interpreter of cells are not affected. `term_close` discards unread output and is `ok` when there is nothing to close.
* While a terminal is open, `info` says `state:"terminal"` and only `term_io`, `term_close`, `info`, `ping`, `savepoint`, `rollback`, `release`, `mark`, `rewind`, `unmark`, `snapshot`, `restore`, `delete` and `template` are possible. Everything else is refused with `errno` 16 and changes nothing. Live processes and jobs of cells go on meanwhile.
* **Checkpoints, templates and branches contain it**, with the waiting program, its size, unread output and input. After a rewind, `state` is that of the checkpoint. Trials are requests of their own and not possible while one is open.
* Without `base64` bytes that are not UTF-8 become U+FFFD and the reply has `lossy:true`. A long character may be cut between two replies: use `base64` for anything that is parsed.
* Unknown fields cause an error before execution. Every reply includes `running`, even on failure. Check `info.pty` before using `term_open` and `term_io`.

### Loopback

    {"op":"process_start","process":4711,"argv":["python3","-m","http.server","8000","--bind","127.0.0.1"]}
    {"op":"wait_port","port":8000}
    {"op":"tcp","port":8000,"stdin":"GET / HTTP/1.0\r\n\r\n"}
    {"op":"connect","connection":99,"port":8000}
    {"op":"stream","connection":99,"stdin":"GET / HTTP/1.0\r\n\r\n","wait_ms":1000}

TCP to servers inside the VM, usually live processes. The agent in the guest connects, always to 127.0.0.1 of the guest: a request has a port and no address. **The Mac is not involved**, no socket is opened there and no port forwarded, and the VM still has no network device.

* `wait_port` connects and closes at once, so the server sees a connection without data. All three that connect try again until somebody listens or `timeout_ms` (1 to 120000) is over: then `code` is 124 and `timed_out` true, and `ok` stays true, as with `exec`.
* `tcp` is one whole exchange: it sends `stdin` (up to 1 MiB), closes that direction, and reads until the server closes or the first byte beyond `limit`, which sets `stdout_truncated`. Sending and reading go on at the same time. If time runs out or the connection breaks, the reply has what had arrived until then.
  A server that closes without reading everything resets the connection. That is `ok:false` with `errno` 104 or 32, also if its answer is complete.
* `connect` makes a connection that stays, under a number from 1 to 281474976710655 that you choose, best at random. It is not a descriptor. There are 16; one more gives `errno` 24, an id that is in use 17.
* `stream` sends and receives. It returns when all input has been taken and there is output, at the latest after `wait_ms` (0 to 120000). **No output is no error.** `input_bytes` is how much was taken, up to 256 KiB at a time: send the rest again. `receive:false` leaves incoming bytes where they are,
  `shutdown:true` closes the sending direction once all input has been taken. `read_eof` says that the server has closed its side and everything has been read, `write_closed` that yours is closed.
* `input_bytes` and `sent` count what the guest's kernel has taken. It keeps up to some MiB for a server that does not read.
* When a connection breaks, what had arrived still comes first. Then every further request that it concerns fails with the same `errno`, never with an end that there was not. The entry stays until `disconnect`, which is `ok` for an unknown id too.
* **Checkpoints, templates and branches contain the connections**, with both ends, their unread bytes and counters, as long as the server is in the VM as well. The copies know nothing of each other.
* Not possible while a terminal is open, and not as a step or trial. Commands do not affect connections, but one that kills all processes of the user kills the servers.
* Unknown fields such as `host` cause an error before the guest sends any data. When `info.loopback` is false, the guest refuses all of these operations except `disconnect`.

### Live processes

    {"op":"process_start","process":81125,"argv":["pylsp"],"cwd":"src"}
    {"op":"process_io","process":81125,"stdin":"...","base64":true,"wait_ms":1000}
    {"op":"process_close","process":81125}

Up to eight commands that go on between requests, such as language servers, debuggers or shells. Each has its own stdin, stdout and stderr. Other commands run, fail and time out
next to them without touching them, and clean up after themselves as strictly as before. A live process runs under the same user, limits and restrictions as any other command.

* `process` is a number from 1 to 281474976710655 that you choose, best at random. It is not a pid. An id that the guest does not know is refused, so a handle from another branch or from
  before a rewind can never reach a different process. `slot` 1 to 8 asks for a certain place, 0 takes the highest free one. A program that cannot be started gives `ok:false` with `code` 126 or 127 and `stderr`, and uses no slot.
* The state is `process slot running paused stdin_closed stdout_eof stderr_eof`, with `code` (0 while running) in the replies and either `pid` or `code` in the list. The end of the process and the end of its output are different things: descendants may
  keep the pipes open, and unread output stays available afterwards.
* `process_io` sends a prefix of `stdin`, `input_bytes` long: send the rest again. A process that does not read is not an error. `shutdown` closes stdin once all of the input has been taken.
  The call returns as soon as there is output or the process or a stream ends, else after `wait_ms`, and at once when the process is paused. If something ended since the last request it says so without waiting.
* Output that you do not ask for stays in the pipes of the guest, 64 KiB each, and then the process waits. `limit` bounds each stream and `max_bytes` both together; with `max_bytes:0` nothing is read and `output_pending` tells whether there is
  something. `readline` ends stdout after the first newline, or gives up to 4096 bytes of a line that is longer or not complete, and leaves the rest where it is.
* `process_signal`: `interrupt` and `terminate` go to the process itself, `pause`, `resume` and `kill` to it and all its descendants. A paused process runs no handler before `resume`, but a signal that it does not handle ends it at once.
  After the process has ended, signals change nothing, except that `kill` still reaches descendants.
* `process_close` kills the whole tree, waits until nothing is left, and frees the slot. For an unknown id it does nothing and is `ok`.
* **Checkpoints contain live processes**, with everything in their pipes, at whatever instruction they are. `mark`, `rewind`, `snapshot`, `restore`, `--from` and the rollback of `exec_many` need no preparation. Rewinding brings back a process that has ended or been closed since,
  gives back the bytes that have been read since, and removes one that was started since. Pause only when you want it to stand still.
* `info.process_slots` reports 8 or 0. Guests without live process support refuse all of these operations except `process_close`.
* What a command writes to a file is on the disk of the VM as usual. Processes of one VM share the user, so a command can signal or debug a live process, like `pkill` in a normal account.

### Background jobs

A job is a command in a numbered slot that goes on while other requests are answered, and that nobody has to read from. Use it for servers, builds and waves of commands; use a live process to talk to a program.

    {"op":"job_start","slot":2,"cmd":"python3 -m http.server 8000"}
    {"op":"job_poll","slot":2,"wait_ms":1000,"limit":4096}
    {"op":"job_stop","slot":2}

* **Slots** 1 to 8 are shared with live processes; a taken one is refused. A job is known by its slot alone, so after going back, or in a branch, slot 2 is whatever was there at that instant. `jobs` lists jobs only, `processes` live processes only.
* **Output** is always taken from the job, however much it writes, and the last 64 KiB of each stream are kept. `limit` asks for the end of that, at most 64 KiB; `stdout_bytes` is what you get, `stdout_total_bytes` what has been written since the start. Reading changes nothing, and a reply has everything that was written
  before its request. The logs stay after the end of the job until `job_stop`.
* **Input** is given at the start, up to 16 MiB, as a file in memory that the job can only read. Without it stdin is empty.
* **End.** A job is over when its program is, with its exit status in `code`, or 128 + the signal. What the program has left behind is killed with the next `job_poll`. `job_stop` kills the whole tree at any time, also a paused one, waits until nothing is left, and frees the slot. The end of an ordinary command, or its timeout, never touches a job.
* `ok:true` means that the request was carried out. A job that has ended with `code` 3 is still `ok:true`. Replies with `ok:false` have no `running`: a program that cannot be started (`code` 126 or 127), a taken or an empty slot, or a field that the request does not have.
* `job_pause` returns once every process of the tree stands still, and `job_poll` of a paused job does not wait. `job_resume` continues it. Both are refused after its end.
* **Time.** The VM runs between requests, so jobs do too. `advance` only waits, for clients that want to give them a certain time.
* Checkpoints of all kinds contain jobs with their logs, running or paused, without preparation. Templates, savepoints, trials and atomic groups too.
* While a request with `wait_ms` waits, the session answers nothing else, and it cannot be cancelled other than by ending the VM. Jobs do not survive the VM.
* While a terminal is open these requests are refused like all others; the jobs go on.
* Guests with `info.background_jobs` set to false refuse all seven job requests. **Run `bloodbox snapshot IMAGE` again after updating the guest agent** so prepared snapshots include the new capabilities.
* In the Docker profile a job can be a `docker run`. As everywhere, ending the client does not end the container.

### Checkpoints and branches

Start with `serve --checkpoints`. A checkpoint holds everything: memory including `/tmp`, vCPUs, interrupt controller, devices and disk.

* `mark` keeps a volatile checkpoint in this session (up to 16, told apart by `name`), `rewind` goes back to it as often as you like,
  `unmark` drops it. All marks vanish with the process, even after SIGKILL.
* `snapshot` stores a named one under `build/checkpoints/IMAGE/`, `restore` replaces the running VM with it, `delete` removes it.
  Names have 1-48 letters, digits, `_` or `-` and are never overwritten. `rewind` without a mark returns to the last restored snapshot.
* **Branch**: `serve --from NAME IMAGE` (or `run --from`) starts an independent VM from a snapshot. Any number can run at once. They share
  unmodified memory and disk blocks copy-on-write, never see each other's changes, survive deletion of the snapshot, and can be
  snapshotted themselves (with `--checkpoints`).
* Every restore gives the guest fresh entropy and the current time before the next command. Output already returned is not undone.
* `bloodbox checkpoints IMAGE` lists and `bloodbox delete IMAGE NAME` removes snapshots from the command line.
* Not available with `--disk`. Without `--checkpoints` these operations are refused; the option costs about 2 ms and 3 MiB per VM.

### Savepoints

    {"op":"savepoint"}                 -> {"ok":true,"ticket":7,"savepoint_depth":1}
    {"op":"rollback","ticket":7}       -> {"ok":true,"ticket":7,"savepoint_depth":0,"rewind_us":487}

A stack of up to 16 levels for attempts within attempts, with `--checkpoints`. Each level is the whole VM like a mark: disk, `/tmp`, interpreter, live processes, connections, terminal, everything unread.

* `rollback` puts the VM back to the newest level and removes that level. `release` removes it and keeps what has changed; the level below can still undo it. Both need the ticket of the newest level. Any other is refused and changes nothing.
* A ticket is an integer from 1 to 2147483647 that never comes again in the same session, whatever is rolled back or restored.
* A 17th level is refused before anything happens. Trials and atomic groups need no level: they work at every depth, also at 16, and leave the stack as it is.
* **Marks**: the stack can stand on marks that were there before. While it has a level, `mark`, `rewind`, `unmark`, `restore` and `trial` with `to_mark` are refused, those with an operation of their own with `errno` 16, because they would leave levels that belong to a state that is gone. Without a level they work as always.
* **`snapshot`, `template`** and branches take the state of the moment. The stack is only in the VMM, not in the guest: a branch or a restored snapshot has `savepoint_depth` 0 in `info` and knows none of the tickets.
* If a savepoint cannot be taken, or a rollback fails before the VM has been touched, the reply is `ok:false`, and state and stack are as before. If the VM cannot be rebuilt after that, the session ends without a reply: there is never a VM with a part of its state.
* It works with checkpoints and prepared snapshots of older versions, because the guest has no part in it.
* A level takes memory for what differs from the next one, in pieces of 256 bytes, and disk space for blocks whose content is not there yet. Writing the same again costs next to nothing once there is a further level.

### Trials

    {"op":"trial","language":"exec","argv":["make","test"],"timeout_ms":60000}

One command as with `exec`, or one cell with `language` and `source`, after which memory, disk and live processes are put back before the reply, whatever the command did: exit with an error, run out of time, or kill everything. The reply is that of `exec` with
`rewind_us`, the time for going back. As with `exec`, `ok` means that the command was run; see `code` for its result. Needs `--checkpoints`; `info` says `trial:true` then.

* By default a trial goes back to the moment just before it. It neither uses nor counts the marks of the session.
* `to_mark:true` goes to the mark without a name instead, which has to exist and stays. The command runs in the current state of the VM, not in that of the mark: after the first such trial the two are the same.
  This saves taking a mark every time.
* The request is checked completely before anything happens. If the command cannot be started, as with a `cwd` that does not exist, the reply is `ok:false` and the VM has been put back all the same.
* A cell sees the resident interpreter, or starts one, and that is put back too, even if the cell ended it. `running` tells how it was at the end of the cell. `forked` is refused here.
* If going back ever fails, the VM ends rather than continue in an unknown state.

### Templates

A template is a snapshot without a name: files that no path leads to, handed as read-only descriptors to the program that started the VM. Any number of independent VMs can start from it. It exists as long as somebody has it open, and
nothing has to be cleaned up, also after a crash.

The controller creates a Unix datagram socket pair, passes one end to `serve --checkpoints` and its number in `BLOODBOX_TEMPLATE_CHAN_FD`. `info` then says `templates:true`. `{"op":"template"}` sends one datagram, the byte `T` with
3 to 7 descriptors in the order state, memory, base disk, changed blocks, and replies `{"ok":true,"fd_count":N}` after that. If anything goes wrong nothing is sent. A new VM gets the descriptors with their numbers in the same order:

    mine, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    vm = subprocess.Popen([BB, "serve", "--checkpoints", "alpine"], stdin=PIPE, stdout=PIPE, pass_fds=[theirs.fileno()],
                          env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(theirs.fileno())})
    ...  # send {"op":"template"}, read the reply
    fds = array.array("i", mine.recvmsg(1, socket.CMSG_SPACE(28))[1][0][2])
    branch = subprocess.Popen([BB, "serve", "--checkpoints", "--from-template", ",".join(map(str, fds)), "alpine"], stdin=PIPE, stdout=PIPE, pass_fds=fds)

A branch can also be started before its template exists. With `--from-template -` it waits for the descriptors on its own socket in `BLOODBOX_TEMPLATE_CHAN_FD`, in a message like the one above: `socket.send_fds(mine, [b"T"], fds)`. Send it before any request.
If the socket or stdin is closed instead, or the controller ends in any other way, the process ends too, up to 4 s later if only the socket was closed. `fork()` in the SDKs works like this: the process of the first fork starts while the template is written. After each fork, one process without a guest waits for the next fork of the same VM. It takes about 3 MiB, does not count towards the limit of VMs, and ends with the source or after 30 s without a fork.

* A template has everything that a snapshot has, including live processes with what is in their pipes. The source goes on, and may end or be deleted, and the descriptors may be closed once the branches have started. Branches get
  fresh entropy and the current time, share unmodified memory and disk blocks, and can make templates themselves if they get a socket.
* `rewind` without a mark goes back to the template, like `--from NAME` to its snapshot: a mark without a name comes first, `unmark` uncovers the template again, and after `restore` of a named snapshot that one takes its place.
  For this the VM keeps the descriptors open.
* `--from-template` cannot be combined with `--mem`, `--cpus`, `--disk`, `--snapshot` or `--from`. The descriptors must be regular files that are open for reading only. The state file knows which files belong to it, so one that is missing, too many, swapped
  or from another template is refused with exit code 125, as is one from another macOS or CPU. It never boots cold instead. IMAGE is only used as the name for named snapshots.
* The VM never waits for the controller. If the socket is full because earlier templates have not been received (macOS queues about 20), or if the other end is closed, the reply is `ok:false`, and the VM goes on.
* An environment variable that is not such a socket, or without `--checkpoints`, is an error at the start. Without the variable nothing is different from before.

### Docker in a VM

`--docker` goes with the image `docker`, and only the two together start an engine. Each without the other is refused, also for named snapshots and templates. Without `--mem` such a VM has 1024 MiB. `info` says `docker:true`, and `guest_docker_engine` is `running` or `ended`.

* **What works**, all of it offline: `docker run` with limits for memory, CPU and processes, volumes, directories of `/workspace`, networks between containers with their names, published ports, `docker build` with BuildKit (stages, cache mounts, secrets), `docker compose`, `save`, `load`, `cp`. All other requests work as in any VM:
  live processes, cells, a terminal for `docker run -it`, and `tcp` or `connect` to a published port.
* **Images** have to be there, because there is no network: nothing can be pulled, and a build cannot install packages. Alpine is included. `scripts/setup-docker.sh NAME...` puts others from `scripts/oci-images.txt` into the image, and `docker load` takes an archive inside a VM.
* **Containers outlive commands.** When a command ends or reaches its timeout, everything that belongs to it is killed, as always. Containers and builds belong to the engine: a `docker run` that times out leaves its container running. Use `--rm`, `docker rm -f`, or a savepoint.
* **Going back takes everything with it**: `rollback`, `rewind`, trials and atomic groups put containers, their processes and memory, images, volumes, networks and the engine back to the same instant. Snapshots and templates contain running containers, and a branch goes on with them where they were.
* With `--disk` images, volumes and stopped containers are kept. At the end the engine gets up to 20 s to stop its containers, and at the next start those with a restart policy run again.
* If the engine does not start within 45 s, nothing runs: exit code 125 with the end of its log, which is `/run/engine.log` in the VM.

**Rights.** Commands are the same as elsewhere: uid 1000, no capabilities, `no_new_privs`. But they may use the socket of the engine, and whoever may do that can become root in this VM, for example with `docker run --privileged -v /:/vm`. That is what this profile is, and why it has to be asked for.
It gives no right outside of the VM: there is still no network, share or device of the Mac in it, and the VMM is in the same sandbox and treats the guest as hostile in any case. What is weaker is the separation inside: such a user can change the agent, and with it what this VM answers. So do not
let users who should not trust each other share a VM of this profile, and give each its own, which takes milliseconds.

### write and edit

Both replace a file in one step: the new content goes to an unnamed file in the same directory, which then takes over the name. If anything fails, for example
because the disk is full, the old content stays and nothing is left behind; after a crash of a `--disk` VM a file has either its old or its new content.
Mode bits and symbolic links are kept. Files with several hard links, extended attributes or another owner, and files in a directory where the user may not create
any, are still rewritten in place. Appending is done in place and undone if it fails. Replacing a file needs room for the old and the new content together.

### read_many

One guest round trip for many files, in the order given, at most 16 MiB together. `ok` is false if any path failed; the others are still returned.
A file cut by `limit` or by the total has `truncated:true`. Paths are literal: no globbing.

Paths are relative to `/workspace`. `encoding` is `utf8` (default) or `base64`; `base64:true` means the same. Failures are
`{"ok":false,"error":"...","errno":N}`. For `exec`, `ok` means the command was run: check `code` and `timed_out`.
If the VM dies, the last line is an `ok:false` and the process exits 1.

Options: `--snapshot`, `--from NAME`, `--checkpoints`, `--mem MIB` (256), `--cpus N` (1), `--timeout MS`, `--limit BYTES`, `--stats`,
`--console`, and `--disk FILE`, which keeps the whole root disk, `/workspace` included, between VMs.
Without `--disk`, everything is discarded at exit.

## How it works

* **Machine** (`src/vm.c`, `src/fdt.c`): RAM, Apple's in-kernel GICv3, one thread per vCPU, PSCI, a generated device tree. No PCI, no firmware.
* **Devices** (`src/virtio.c`): virtio-mmio block, a console port used as the agent channel, and a balloon that only reports free pages. Nothing else exists: no NIC, no host share.
* **Kernel** (`kernel/`): Linux 6.18.71 LTS, built natively on macOS from `allnoconfig` plus `bloodbox.config`. No modules, no network drivers; loopback works.
  `docker.config` adds namespaces, resource controllers, overlayfs, bridges and packet filters for the Docker profile only, in a build of its own. It ticks at 1000 instead of 100 Hz: removing the network of a container waits for the tick several times, and `docker run` took 118 ms instead of 49, with 4 vCPUs 262 instead of 67.
* **Agent** (`guest/agent.c`): a 51 KiB freestanding PID 1. Mounts the disk, then serves a binary protocol (`src/proto.h`).
* **Process trees**: as long as there is no live process, everything in the guest but the agent belongs to the current command, and killing all processes until none is left is exact. With live processes, each of them and the current command is in a cgroup (v2) of its own.
  The kernel starts a process inside its group, kills, freezes and counts a group as a whole, and lets nobody leave: the files that control this belong to root and are mounted at no path. The ordinary kernel has no resource controllers.
  The interpreter of cells has a cgroup of its own as well. For a forked cell it is moved into that of commands and back, so that whatever the cell starts can be told from what was there before and killed as a whole.
  The agent keeps no output, only the pipe ends; `readline` looks at a duplicate of the pipe (`tee`) before taking a line. The host remembers nothing about processes.
* **Jobs**: each has a thread in the agent that only moves bytes from the two pipes of the job into two rings of 64 KiB. It exists as long as the job; without jobs the agent has one thread as before. Before a reply the agent holds that thread off and takes what is still in the pipes itself. When a job ends, all its processes are dead first,
  and then the thread empties the pipes and goes, so nothing has to be waited for by the clock.
* **Pausing the VM** for a checkpoint: all vCPUs halt first, and only then each saves its registers and interrupts, all at the same time.
* **Docker engine**: with `bb.docker` on the kernel's command line the agent starts `scripts/docker-engine.sh` of the image as root, after the first request has set the clock, and answers that request once the engine does. The engine has a cgroup of its own and counts as a live process, so that commands are
  always in groups too and ending one cannot hit the engine or a container. A VM tells after every start and restore whether it has an engine. That is compared with `--docker` before any request is served, whatever files it came from.
* **Cells**: a short program in the agent makes `sh`, `python3` or `node` read sources one after another from a socket on fd 3, and report the end of each there, so that no output can be mistaken for it. A shell also says when it is about to evaluate one. A shell gets its source as a file in memory that it can only read. The agent takes one well-formed answer per cell and ends the interpreter for anything else.
* **Terminal**: the agent opens a pair in `devpts` as the user and starts the command in a cgroup of its own. It keeps the program's end open too, so that no output is lost when the last program closes it, and "empty after everything in the group is dead" is the exact end. Nothing is buffered outside the kernel's terminal.
  The agent tells the host after every start and restore whether a terminal is open. The host remembers no more than that.
* **Loopback**: nonblocking sockets of the agent, with these details. Small writes go out at once, and what arrives is acknowledged at once: otherwise a line sent in two pieces and answered in two takes 52 ms instead of 0.09, because each side waits for the other. A connection to a port from which outgoing connections get their own
  takes its own from another part of that range: otherwise one that finds nobody can connect to itself, which `wait_port` took for a server in 9 of 33250 calls. And its port can be taken by a server that starts later, if that sets `SO_REUSEADDR` as nearly all do.
* **Disks**: real ext4 images of the distributions. A disposable VM reads the shared image and writes changed blocks to a private file that is unlinked before the guest starts, so all VMs of an image share one copy in the macOS file cache. `--disk` uses an APFS clone instead.
  ext4 normally writes a file out as soon as it is truncated or replaced, so that a crash cannot leave it empty. On a disposable disk, which no crash outlives, that is turned off (`noauto_da_alloc`); with `--disk` it stays on.
* **Snapshots**: `bloodbox snapshot IMAGE` boots, warms the shell with fixed commands, starts `node` and `python3` once if the image has them, then stores RAM, vCPU, GIC, device state and disk (about 3 s). Restoring maps RAM copy-on-write, so clean pages are shared between VMs. Before the first command the agent gets fresh entropy and the current time.
  The interpreter has ended when the state is saved, but its files stay in the guest's memory: a first `node -e` takes about 14 ms instead of 23, a first `python3 -c` 8 instead of 9.5. For Node this adds 57 MiB to the snapshot on disk and about 3 ms to a fork, for Python 9 to 13 MiB and 1 ms. An interpreter that fails, or takes over 10 s, does not prevent the snapshot. Cold boots and the Docker profile do without.
* **Changed disk blocks** (`src/cow.c`): a refcounted map leads from 4 KiB disk clusters to blocks in the private file. A mark shares the map and a rewind returns to it, without any file operation; a block that a mark needs is never overwritten. Blocks that a rewind or `unmark` frees are reused, and space at the end of the file is given back.
* **Live checkpoints** (`src/broker.c`): the VM is paused while memory and disk map are captured. A mark keeps memory in the process, shared copy-on-write with the running VM, so taking one does not copy it; `snapshot` writes touched memory to a file with eight threads and up to 32 MiB of changed blocks to another. Beyond that it usually clones the block file, and the VM writes to a new one from then on, because macOS can stall writes to a file that was just cloned. Restored VMs and branches read the snapshot's blocks in place and write to their own file. If a VM ever has too many block files, they are merged or, in the worst case, it goes on writing to the cloned one: slower, never wrong. A restore destroys the VM and rebuilds it in the same process. Apple's calls for the complete interrupt controller state take 2 ms to save and 1.2 ms to load. Only the registers of the vCPUs and our devices change after boot, so a mark, savepoint or template does without the rest, and only named snapshots store a complete state. It has those registers and, once per session, checks that all other interrupts are off and notes their 280 or so nonzero settings, which going back writes one by one. If there is anything else in the controller it combines them with a complete state from earlier in the session.
* **Levels of memory** (`src/undo.c`): savepoints, trials and atomic groups do not use the copy-on-write of macOS, which does not tell which pages have changed. Instead `hv_vm_protect` takes away write access to all of RAM. The first write to a page ends in the VMM, which keeps the old content and permits it; a program that writes page after page gets up to 16 at once. Writes by the virtio devices go the same way. Going back writes these pages, and only these, into the RAM of a new VM.
  Once there is a further level, the pages of the one below are compared with their successors between requests, or at the latest with the next savepoint: equal ones are dropped, and of others only the blocks of 256 bytes that differ are kept, if these are at most 48 of 64. When its successor goes, such a page is put together again. Trials and groups keep the pages that commands usually write in advance.
* **Repeated blocks on disk**: while there are savepoints, a table of the last 16384 blocks by hash finds one with the same content. The block itself is then compared, never only the hash, and its reference count goes up instead of writing it again.
* **What exports contain**: blocks of the present state are either copied to a new file, always up to 32 MiB, or the block files are cloned and all other blocks are cut out of the clones (`F_PUNCHHOLE`) before anyone gets the files. The cheaper way is chosen by the number of pieces: a cut takes about 8 us, a copy 1.5 us per piece and 0.5 us per block. After a copy the VM goes on with it, so that the next export has less to do. The cuts are made while the VM runs again.
* **Templates** are written like snapshots, but the helper creates each file, opens it a second time for reading only and unlinks it at once. The VMM writes state, memory and up to 32 MiB of blocks and closes its descriptors. Only then does the helper send the others.
  The helper closes its own copies of the writable ones after that, because the last close of a new file takes macOS 1.5 ms for Alpine and 4.5 for Node.
  No flush to the drive is needed, because a template does not survive a restart of the Mac anyway, and the interrupt controller state is taken as for a mark. A SIGKILL of the helper between creating and unlinking could leave an empty file in `build/tmp`; the next VM with `--checkpoints` removes such files.
* **Memory**: the kernel image is mapped copy-on-write and shared too. The guest reports free memory through a virtio balloon, and `serve` asks it to drop a page cache above 32 MiB after 1 s without requests. What an interpreter's snapshot already contained does not count, because all its VMs share it. RAM consists of separate 2 MiB mappings (4 MiB above `--mem 512`) because macOS only frees whole memory objects.

## Isolation

Commands run as uid 1000 with no capabilities, an empty bounding set and `no_new_privs`, on a `nosuid,nodev`
root. File operations use the same uid and `openat2(RESOLVE_BENEATH)`. The host treats the agent as
untrusted. It checks guest addresses, descriptors and message lengths, then closes unrelated inherited descriptors.
Before the guest receives user input, and before a restored guest runs at all, the VMM enters a macOS sandbox that restricts file opens, network access, process creation and service lookup.
Compiling its rules takes 4 ms. The first VM keeps the result in `build/sandbox`, readable and writable for you only. It is used with the same rules and the same macOS build only, else it is made again; delete it at any time.
A separate helper forked before sandboxing validates checkpoint names, creates files and passes descriptors.
Treat that helper, its storage and all VMs using the same snapshots as one trust domain.
The socket for templates belongs to that helper alone. The VMM closes it before the guest starts and can only ask for a template of itself to be sent.

## Measurements

See the [development results and raw samples](bench/results/README.md) for the M5 Max tests, including the [multi-vCPU checkpoint fix](bench/results/README.md#version-0150). The VMM waits for all vCPUs to stop before saving any CPU state. Recreate prepared snapshots after upgrading so the guest can start background jobs.

## Limitations

* The guest has no external network, so it cannot fetch packages. Bake tools into an image instead. Loopback stays in the guest, and nothing on the Mac can connect to it other than through `serve`.
* Loopback is TCP over IPv4 to 127.0.0.1. A server that listens only on `::1`, another address of 127.0.0.0/8 or a Unix socket is not reached, and there is no UDP.
* A server without `SO_REUSEADDR` on a port from 32768 to 60999 can fail to start because a connection, also one of the agent, has that port as its own. This is so on any Linux.
* Memory goes back to macOS only when a VM is idle, in whole free 2 MiB chunks, about 3 to 6 s after the last request. Snapshot VMs keep private copies of template pages (at most the size of the snapshot's RAM data, about 30 MiB) until exit. `run` does not trim.
* One interpreter per VM. Several states at the same time need branches.
* One terminal per VM, and nothing else runs next to it but live processes, jobs and what cells have left in the background. Use a live process for a program that needs no terminal.
* The terminal returns raw output. There is no screen model: programs that draw need a terminal emulator on the client's side.
* While a `term_io` waits, the session answers nothing else, not even a `term_close`.
* A command that kills all processes of its user (`kill -9 -1`), also one in the terminal, reaches the interpreter and live processes too. The next cell says that the state is gone.
* JavaScript cells cannot use `import()`, only `require`. A top-level `let` or `const` cannot be declared again in a later cell.
* `forked` copies one thread only and is refused for Python programs that have started others. Node cannot be copied at all.
* The first command after an idle trim re-reads its programs from the host cache.
* Background processes do not survive their command, by design. Live processes and jobs do, at most eight together.
* A template is a copy of all memory in use at that moment, written to the file cache: one of a VM with 400 MiB in use takes about 40 ms and as much space. Templates of branches do not share memory with the template they come from.
* The descriptors of a template can be read by whoever gets them, and contain everything that was in the VM.
* If the guest runs out of memory, its kernel kills the process that uses most, which may be a live one: it then has `code` 137. Give a VM with language servers more `--mem`.
* While a `process_io`, `stream`, `tcp`, `connect` or `wait_port` waits, the session answers nothing else. Use a short `wait_ms` to alternate between processes and connections.
* A branch or rewind repeats the memory of live processes, including random state that a program keeps for itself. The guest kernel gets fresh entropy, but a program that already holds a key or a seed has the same one in every branch.
* A server that talks to several clients of its own has all of them in a branch too. Only what is inside the VM can be: there is nothing else.
* A live process sees the wall clock jump after a restore; its monotonic clock continues from the checkpoint.
* Snapshot VMs of one template share kernel address randomization, and any state of processes in the template (only the agent). Use cold boots where that matters.
* Snapshots are tied to the exact macOS build and CPU model and are refused elsewhere; rerun `bloodbox snapshot`. They fix memory and CPU count.
* `--disk` flushes on orderly exit. After a crash, unsynced writes are lost and the ext4 journal recovers.
* `snapshot` copies touched guest memory, so it takes longer with more of it. It calls `fsync`, but not a full drive flush: a power cut may lose the newest one.
* A process grows by about 12 KiB for each vCPU that a rewind or restore recreates, levelling off about 33 MiB above its start after some thousand vCPUs. macOS 27.3 keeps that much for `hv_vcpu_create`, also in a program that does nothing else, and frees it at exit. Keeping the vCPUs would avoid it, but Apple documents that interrupt controller state may only be set before vCPUs have run.
* The block files of a *running* VM keep out-of-date blocks of large overlays (over 32 MiB of changed blocks) until all blocks of a file are replaced or the files are merged. This costs space on the drive. New snapshots and templates omit discarded blocks. `info` reports `disk_blocks_bytes`, `disk_file_bytes` and `disk_files`.
* If rebuilding the VM fails halfway through a rollback, rewind or restore, the session ends.
* A level can take up to `--mem` if everything changes, and there is no limit other than the number of levels. `savepoint_memory_bytes` tells. If memory for a page cannot be had while the guest runs, the session ends.
* The newest level has whole pages of 16 KiB, also for a change of one byte. Marks always have: they still use the copy-on-write of macOS, compare nothing, and are not in the two figures for savepoints. `savepoint_disk_bytes` includes blocks of marks below the stack.
* **Exports do not securely erase old data.** APFS can retain discarded blocks in free space and the running VM can retain them in its block files. Older development snapshots may also contain discarded blocks. A new export leaves the original files unchanged.
* What the guest itself has deleted is part of its present state until ext4 uses the space again: free blocks of the file system and free pages of RAM are exported as they are.
* Savepoints undo what is in the VM. Output that was returned, and snapshots and branches that were made, stay.
* Some early tests used `head -c 5M`, which BusyBox rejects, and so checked empty files on Alpine. They now use real data and pass.
* The guest clock pauses while the Mac sleeps and is not corrected afterwards.
* The sandbox uses `sandbox_compile_string` and `sandbox_apply`, the two halves of `sandbox_init`. Apple marks the latter deprecated but still supports it, and does not document the former.
* **Docker profile**: no pulls and no package installs, for want of a network. Linux/arm64 images only, no emulation. No swap, no user namespaces, no AppArmor or SELinux, no `docker run --device` for want of devices, no swarm overlay networks, no IPv6 between containers. The engine warns about the missing swap limit when `-m` is used.
  A lookup of a name that does not exist fails after a second or more instead of at once. The first write to each page after a savepoint is slower, and a `docker exec` or `docker run` touches thousands. The engine ID, and random state in the memory of programs, are the same in all branches. The disk has 8 GiB, and an image needs about its size twice, packed and unpacked.
* The name `docker` is reserved for the `--docker` profile. Rename any custom image that uses that name.
* The Ubuntu image is the official Ubuntu Base: no Python or compilers.
* Rebuild any kernel from the earliest development tests. The original `allnoconfig` build omitted PAN, E0PD/KPTI support and the Spectre-BHB mitigation. Use `make setup` with the [current configuration](kernel/bloodbox.config).
* This has had no external security review.

## Sources

SHA-256 pins are in `scripts/sources.txt`; `fetch.sh` refuses anything else. When pinning (2026-12-29) the OpenPGP signatures verified
for Linux (Greg Kroah-Hartman, 647F28654894E3BD457199BE38DBBDC86092693E), Alpine (Natanael Copa), Ubuntu
(CD Image signing key, 843938DF228D22F7B3742BC0D94AA3F0EFE21092) and GNU make/sed. e2fsprogs was checked against kernel.org's signed
checksum list only. Keys came from the publishers' sites or keyservers over HTTPS, not from a prior web of trust.
The Docker engine and the images for it are pinned by the digest of their manifests, like all Docker Official Images here (2026-12-30); signatures were not checked.
