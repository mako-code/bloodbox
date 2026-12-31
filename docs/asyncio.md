# Python with asyncio

<!-- toc -->
- [Run several VMs](#run-several-vms)
- [Forks and templates](#forks-and-templates)
- [Cancellation](#cancellation)
- [Full systems](#full-systems)
<!-- /toc -->

`AsyncBox` has the methods of [`Box`](vms.md), but you `await` them. Use it when your program is already asynchronous or drives many VMs at once.

## Run several VMs

```python
import asyncio
from bloodbox import AsyncBox

async def greet(name):
    async with AsyncBox("alpine") as vm:
        await vm.write("name", name)
        result = await vm.exec('echo "hello $(cat name)"')
        return result["stdout"].strip()

async def main():
    print(await asyncio.gather(greet("ada"), greet("alan")))  # => ['hello ada', 'hello alan']

asyncio.run(main())
```

One VM still handles its requests in order, also when several tasks use it. Different VMs run at the same time.

## Forks and templates

Creating a template, fork or pool is a call, so it needs its own `await`. `map` runs a function in a fresh copy for each item:

```python
import asyncio
from bloodbox import AsyncBox

async def evaluate(child, label):
    await child.write("token", label)
    return await child.read("token")

async def main():
    async with AsyncBox("alpine") as vm:
        await vm.write("token", "base")

        async with await vm.template() as template:
            print(await template.map(["a", "b"], evaluate, concurrency=2))  # => ['a', 'b']

        print(await vm.read("token"))  # => base

asyncio.run(main())
```

| Python | With asyncio |
| --- | --- |
| `with vm.fork() as copy` | `async with await vm.fork() as copy` |
| `with vm.template() as template` | `async with await vm.template() as template` |
| `with template.sessions(2) as pool` | `async with await template.sessions(2) as pool` |
| `with template.pool(2) as pool` | `async with await template.pool(2) as pool` |
| `with template.rollouts(2) as workers` | `async with await template.rollouts(2) as workers` |
| `with pool.acquire(timeout=10) as child` | `async with pool.acquire(timeout=10) as child` |
| `with vm.savepoint() as decision` | `async with vm.savepoint() as decision` |
| `with vm.open_artifact(path) as file` | `with await vm.open_artifact(path) as file` |

`decision.commit()` stays without `await`. Probes of pools and sessions can be asynchronous functions. For a snapshot in the background, `pending = await vm.begin_snapshot(name)` returns once the VM is captured, and `await pending` once it is saved.

## Cancellation

Cancelling a task is safe, but what happens depends on when:

- **Before its request started,** only that request is dropped.
- **While it is running,** the VM is ended, because its state is unknown. Waiting requests fail.
- **Inside a savepoint,** the level is rolled back even after a `commit()`.
- **During a rollout,** the whole group stops.
- **While waiting for a background snapshot,** the snapshot is still saved.

To limit a command and keep the VM, use `timeout_ms` instead of `asyncio.timeout`.

## Full systems

`AsyncSystem` is the asynchronous version of [`System`](systems.md), including its console and guest service.

<!-- nav -->

---

← [Connect an agent with MCP](mcp.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [JavaScript and TypeScript](javascript.md) →

<!-- /nav -->
