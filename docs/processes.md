# Processes and servers

<!-- toc -->
- [Background jobs](#background-jobs)
  - [Keep the VM running](#keep-the-vm-running)
- [Talk to a process](#talk-to-a-process)
  - [Fork a conversation](#fork-a-conversation)
- [Terminals](#terminals)
- [Servers](#servers)
<!-- /toc -->

Processes started by `exec` end with their command. For a server, a watcher or a program you talk to, use one of these:

| You want to | Use |
| --- | --- |
| Start a program and look at its log later | [`start_job`](#background-jobs) |
| Send input and read output as it goes | [`popen`](#talk-to-a-process) |
| Use a program that needs a terminal | [`term_open`](#terminals) |

A VM has eight slots, shared by jobs and interactive processes. All of them are part of the machine, so a [fork](forks.md) or [snapshot](snapshots.md) contains the running program, with its memory and unread output.

## Background jobs

<!-- vm: "python", memory=256 -->
<!-- needs: python -->
```python
vm.write("message", "hello")

with vm.start_job(["python", "-m", "http.server", "8080", "--bind", "127.0.0.1"]) as server:
    vm.wait_port(8080)
    print(vm.http(8080, "/message").text)  # => hello
```

The `with` block stops the job at the end. Without it, call `stop()`. A job that has finished keeps its slot until then.

| Method | Effect |
| --- | --- |
| `poll()` | Status and the latest output |
| `wait()` | Wait until the job ends |
| `pause()`, `resume()` | Stop and continue the whole process tree |
| `stop()` | End it and free its slot |

Jobs use slot 1 unless you pass `slot`. `vm.jobs()` lists them, and `vm.job(slot)` gets a job back, for example in a fork. A job keeps the last 65,536 bytes of each stream.

```python
job = vm.start_job("for i in 1 2 3; do echo line $i; done", slot=2)
result = job.wait()
print(result["code"], result["stdout"].split("\n")[2])  # => 0 line 3
job.stop()
```

### Keep the VM running

A Linux VM only runs during a call. A job therefore makes progress while you use the VM, and stands still while you do something else. There are two ways to give it time:

```python
job = vm.start_job("sleep 0.2; echo done > finished")
vm.advance(500)  # let the guest run for 500 ms
print(vm.read("finished"))  # => done
```

`keep_running` runs the VM between your calls for as long as the block lasts:

```python
import time

with vm.keep_running():
    job = vm.start_job("sleep 0.2; echo done > finished")
    time.sleep(0.6)
    print(vm.read("finished"))  # => done
```

Use it when something outside the VM waits for the server, such as a [linked VM](clusters.md). On macOS, VMs always run, and `keep_running` works without doing anything special.

## Talk to a process

`popen` gives you the standard input and output of a running program. `communicate` sends the input, closes it and collects the rest:

```python
with vm.popen("sort") as process:
    result = process.communicate(b"pear\napple\n")
    print(result.stdout)  # => b'apple\npear\n'
```

For a conversation, use `io`. It sends what the program accepts, returns what is there and never waits longer than `wait_ms`:

```python
with vm.popen("while read name; do echo hello $name; done") as process:
    print(process.io(b"ada\n", readline=True, wait_ms=1000).stdout)  # => b'hello ada\n'
    print(process.io(b"alan\n", readline=True, wait_ms=1000).stdout)  # => b'hello alan\n'
```

A full pipe may take only part of your input. `accepted` says how much, so send the rest in the next call. With `readline=True`, later lines stay in the guest until you ask for them.

`communicate` has limits for time and size. If one is reached, `ProcessTimeout`, `ProcessLimit` or `ProcessPaused` tells you in `accepted` and `partial` what was transferred. The process is still there. Keep the bytes you have when you continue. `interrupt`, `terminate`, `kill`, `pause` and `resume` control it.

### Fork a conversation

The bytes that you have not read yet are part of the machine. A fork can give a different answer to the same question:

```python
with vm.popen("printf 'first\\nsecond\\n' && cat") as process:
    print(process.io(readline=True, wait_ms=1000).stdout)  # => b'first\n'

    with vm.fork() as child:
        copy = child.attach_process(process.id)
        print(process.communicate(b"left").stdout)  # => b'second\nleft'
        print(copy.communicate(b"right").stdout)  # => b'second\nright'
```

Output that your program has already received is outside the VM. No rollback can take it back.

## Terminals

Some programs behave differently without a terminal. `term_open` starts one in a real pseudoterminal:

```python
vm.term_open(["/bin/sh", "-i"], rows=24, cols=80)
reply = vm.term_io("echo $((6 * 7))\n", wait_ms=1000)
while "42" not in reply["stdout"]:
    reply = vm.term_io(wait_ms=1000)
vm.term_close()
```

The output is what a terminal would receive, including the echo of your input and control sequences. Check `input_bytes` before you send more, and `running` to see whether the program is still there. A VM has one terminal. While it is open, other commands are not possible.

## Servers

A server in the guest listens on the guest's own `127.0.0.1`. You reach it through the VM, not over the network of your host, and no port is opened on the host.

| Method | Use |
| --- | --- |
| `wait_port(port)` | Wait until something listens |
| `http(port, path)` | One HTTP request. Returns `status`, `headers`, `body`, `text` and `json()` |
| `tcp(port, data)` | Send data, close the sending side and read the answer. `tcp_bytes` for binary data |
| `connect(port)` | A connection that stays open |

<!-- vm: "python", memory=256 -->
<!-- needs: python -->
```python
vm.write("echo.py", """
import socketserver
class Echo(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            self.wfile.write(line.upper())
socketserver.TCPServer(("127.0.0.1", 7000), Echo).serve_forever()
""")
with vm.start_job(["python", "echo.py"]):
    with vm.connect(7000) as connection:
        connection.sendall(b"hello\n")
        print(connection.readexactly(6))  # => b'HELLO\n'
```

The guest owns the connection, so it survives a fork: call `child.connection(connection.id)` there. A VM can have 16 of them. `vm.connections()` lists them with their byte counts. A `StreamTimeout` reports in `sent` and `partial` how far a transfer got. Do not read ahead over a point where you take a checkpoint, because bytes in your program are not part of it.

To let a guest call servers on the internet, see [network access](network.md).

<!-- nav -->

---

← [Files and edits](files.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Network access](network.md) →

<!-- /nav -->
