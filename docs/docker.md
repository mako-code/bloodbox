# Docker in a VM

<!-- toc -->
- [Run a container](#run-a-container)
- [Build and run more](#build-and-run-more)
  - [Timeouts](#timeouts)
- [Copy the engine](#copy-the-engine)
- [Security](#security)
- [On macOS](#on-macos)
<!-- /toc -->

The Docker image contains its own Docker engine. An agent can build and run containers without access to the Docker of your host, and you can fork or undo the engine with everything in it.

Build it once with `make containers`. It works on Linux and macOS.

## Run a container

<!-- needs: containers smp -->
```python
from bloodbox import Box

with Box("docker", docker=True, memory=2048, cpus=4) as vm:
    engine = vm.containers
    image = engine.load("alpine")
    result = engine.run(image, ["sh", "-c", "id -u"], user="1000:1000",
                        memory=96, cpus=1, pids=48, read_only=True)
    print(result["stdout"])  # => 1000
```

The engine has no network. Images have to be in the VM already: `load` imports the `alpine` and `ubuntu` archives from the build. A VM needs at least 512 MiB. The default is 1,024.

## Build and run more

| Method | Use |
| --- | --- |
| `engine.load(name)` | Import an included image |
| `engine.build(tag, context=..., dockerfile=..., build_args=...)` | Build an image, without network |
| `engine.run(image, command)` | Run one container and remove it |
| `engine.run_many(...)` | Run several, a limited number at a time |
| `engine.start(image, command)` | A long-running container for a `with` block |

A started container has `exec`, `logs`, `inspect`, `stats`, `pause`, `resume`, `restart` and `remove`.

The helpers turn off networking and image downloads, drop all capabilities and forbid new privileges. Set `user`, `memory`, `cpus`, `pids` and `read_only` for each container yourself. `workspace="ro"` and `data="rw"` mount directories of the guest.

### Timeouts

If `engine.run` times out, its container is removed. `container.exec` and the plain `docker` command only end the client, and the program in the container can continue. Pass `remove_on_timeout=True` to `container.exec` to remove the container in this case.

## Copy the engine

A fork or snapshot includes the engine and all running containers. Stop programs that write before you save only a [disk](disks.md).

## Security

Whoever can use the Docker socket is effectively root **in this VM**. The VM is still the boundary to your host, whose own Docker socket is never passed on. A `Box` without `docker=True` has no engine. Use a separate VM for each trust domain.

The engine cannot be combined with [network access](network.md), [private links](clusters.md) or another kernel.

## On macOS

`make setup` and `make containers` build an arm64 engine with an Alpine image, and a prepared snapshot. Open it like this:

```text
Box("docker", docker=True, snapshot=True, checkpoints=True)
```

On macOS, `load` only checks that an image is there. Add others with `docker load` in the guest or by building them.

<!-- nav -->

---

← [Volumes and disks](disks.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Linked VMs and clusters](clusters.md) →

<!-- /nav -->
