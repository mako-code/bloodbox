# Cookbook

<!-- toc -->
- [Run code that a model wrote](#run-code-that-a-model-wrote)
- [Give tools to your own agent loop](#give-tools-to-your-own-agent-loop)
- [Pick the best of several fixes](#pick-the-best-of-several-fixes)
- [Try a database migration](#try-a-database-migration)
- [Find a flaky test](#find-a-flaky-test)
- [Prepare a project once](#prepare-a-project-once)
- [Test two branches of a conversation](#test-two-branches-of-a-conversation)
- [Use a VM in a script](#use-a-vm-in-a-script)
<!-- /toc -->

Complete solutions for common jobs. Each one runs as shown.

## Run code that a model wrote

Give each piece of code a new VM, a time limit and a limit on the host, and return only what a model needs to see:

<!-- needs: python limits -->
```python
from bloodbox import Box

def run_untrusted(code, timeout_ms=5000):
    with Box("python", memory=256, limits={"cpus": 1, "memory": 384}) as vm:
        vm.write("main.py", code)
        result = vm.exec(["python", "main.py"], timeout_ms=timeout_ms,
                         limit=8000, capture="head_tail")
        if result["timed_out"]:
            return "The program ran out of time."
        return result["stdout"] + result["stderr"]

print(run_untrusted("print(sum(range(10)))"))  # => 45
print(run_untrusted("while True: pass", timeout_ms=500))  # => The program ran out of time.
```

The code has no network and cannot see your files. The [security notes](../SECURITY.md) say what this does not cover.

## Give tools to your own agent loop

If your framework does not use MCP, map tool calls to methods. Relative paths cannot leave the workspace, and errors become text that the model can react to:

```python
from bloodbox import Box, ToolError

def call_tool(vm, name, arguments):
    tools = {
        "run": lambda a: vm.exec(a["command"], timeout_ms=60000, capture="head_tail"),
        "read": lambda a: {"stdout": vm.read(a["path"])},
        "write": lambda a: vm.write(a["path"], a["content"]),
        "edit": lambda a: vm.edit(a["path"], a["old"], a["new"]),
    }
    try:
        result = tools[name](arguments)
    except ToolError as error:
        return f"Error: {error}"
    output = result.get("stdout", "") + result.get("stderr", "")
    return output or ("Done" if result.get("ok", True) else f"Exit code {result['code']}")

with Box("alpine") as vm:
    print(call_tool(vm, "write", {"path": "a.sh", "content": "echo hi"}))  # => Done
    print(call_tool(vm, "run", {"command": "sh a.sh"}))  # => hi
    print(call_tool(vm, "read", {"path": "b.sh"}).startswith("Error"))  # => True
```

After the session, `vm.diff()` returns [everything the agent changed](files.md#export-your-changes).

## Pick the best of several fixes

Ask a model for several answers and test all of them from the same state. Each candidate gets a clean copy of the project:

```python
from bloodbox import Box

candidates = [" * ", " + ", " / "]

def plan(operator):
    return [
        {"op": "write", "path": "add.sh", "data": f'echo "$(( $1{operator}$2 ))"\n'},
        {"op": "exec", "cmd": 'test "$(sh add.sh 7 3)" = 10'},
    ]

with Box("alpine") as vm:
    with vm.template() as template, template.rollouts(2, language="steps") as workers:
        results = workers.map([plan(c) for c in candidates])

print([c for c, r in zip(candidates, results) if r["ok"]])  # => [' + ']
```

## Try a database migration

Keep the server and its data in memory, run the migration in an attempt, and commit only if the data is still right. This uses SQLite, and works the same with a running PostgreSQL:

<!-- needs: python -->
```python
from bloodbox import Box

with Box("python", memory=256) as vm:
    vm.checked("python", source="""
import sqlite3
db = sqlite3.connect("app.db")
db.execute("create table users (name text)")
db.executemany("insert into users values (?)", [("ada",), ("alan",), (None,)])
db.commit()
""")

    with vm.attempt() as attempt:
        vm.python("""
db.execute("create table users2 (name text not null)")
db.execute("insert into users2 select name from users where name is not null")
db.execute("drop table users")
db.execute("alter table users2 rename to users")
db.commit()
""")
        check = vm.python('print(db.execute("select count(*) from users").fetchone()[0])')
        if check["stdout"].strip() == "3":
            attempt.commit()

    print(vm.python('print(db.execute("select count(*) from users").fetchone()[0])')["stdout"])  # => 3
```

The migration lost a row, so the attempt was not committed. The file, the open connection and the interpreter are back where they were.

## Find a flaky test

Run a test many times from exactly the same moment. Whatever differs between the runs is not the starting state:

```python
from bloodbox import Box

with Box("alpine") as vm:
    vm.write("flaky.sh", 'test $(( $(od -An -N1 -tu1 /dev/urandom) % 4 )) != 0\n')
    with vm.template() as template, template.rollouts(4) as workers:
        results = workers.map(["sh flaky.sh"] * 40)

failures = sum(not r["ok"] for r in results)
print(0 < failures < 40)  # => True
```

## Prepare a project once

Install the dependencies one time and start each task from the result, also tomorrow and from another program:

<!-- needs: node link network -->
```python
from uuid import uuid4
from bloodbox import Box, Snapshot

name = "ready-" + uuid4().hex  # use a fixed name in your program

with Box("node", memory=1024, allow_hosts=["registry.npmjs.org"]) as vm:
    vm.write("package.json", '{"dependencies": {"is-odd": "3.0.1"}}')
    vm.checked("exec", cmd="npm install", timeout_ms=110000)
    vm.snapshot(name)

project = next(s for s in Snapshot.list(image="node") if s.name == name)
with project.branch() as task:  # without network access
    print(task.exec("node -p 'require(\"is-odd\")(3)'")["stdout"])  # => true
project.delete()
```

If the preparation depends on the task, [remembered commands](remember.md) find the right state by themselves.

## Test two branches of a conversation

A server with a session, or a chat with a model in the guest, can be copied in the middle. Both copies continue from the same open process:

```python
from bloodbox import Box

with Box("alpine") as vm:
    program = "read name; echo hello $name; read question; echo $name asks $question"
    with vm.popen(program) as process:
        print(process.io(b"ada\n", readline=True, wait_ms=1000).stdout)  # => b'hello ada\n'
        with vm.fork() as other:
            print(process.communicate(b"why\n").stdout)  # => b'ada asks why\n'
            print(other.attach_process(process.id).communicate(b"how\n").stdout)  # => b'ada asks how\n'
```

## Use a VM in a script

`run` is an ordinary command, so it fits into shell scripts and CI. This runs a formatter in a VM and stores its changes as a patch:

```sh
./bloodbox pack app-1 . HEAD
./bloodbox run --workspace app-1 --timeout 300 --patch changes.patch \
  alpine 'sed -i "s/[ \t]*$//" *.md'
git apply --stat changes.patch
```

It returns the exit status of the command, also when it writes a patch.

<!-- nav -->

---

← [Cloud disks on Linux](cloud.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Performance](performance.md) →

<!-- /nav -->
