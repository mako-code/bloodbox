# Linked VMs and clusters

<!-- toc -->
- [Link two VMs](#link-two-vms)
- [Create a cluster](#create-a-cluster)
  - [Let the others run](#let-the-others-run)
- [Copy a cluster](#copy-a-cluster)
- [Roll back a cluster](#roll-back-a-cluster)
- [Save a cluster](#save-a-cluster)
- [Inspect the network](#inspect-the-network)
<!-- /toc -->

Some tests need more than one machine: a client and a server, a database and its replica, three nodes of a queue. Bloodbox can connect VMs with a private network, and copy or rewind the whole group at one consistent moment.

This page needs Linux and `make link`.

## Link two VMs

A `Link` is a cable between two VMs:

<!-- needs: link python -->
```python
from bloodbox import Box, Link

with Link() as line, Box("python", memory=256, link=line.left) as server, \
        Box("alpine", link=line.right) as client:
    server.write("answer", "ready")
    with server.start_job(["python", "-m", "http.server", "8080", "--bind", "0.0.0.0"]):
        server.wait_port(8080)
        with server.keep_running():
            print(client.exec("wget -qO- http://peer:8080/answer")["stdout"])  # => ready
```

The addresses are `10.77.0.1` and `10.77.0.2`, and each VM reaches the other as `peer`. There is no gateway to your network or the internet.

`keep_running` matters here. A Linux VM only runs during a call, so the server has to run while the client waits for it.

> [!NOTE]
> The two VMs are independent. If you rewind one, the other still has everything it received, and their connections no longer fit together. A fork of a linked VM starts with its cable unplugged. To rewind or copy both, use a cluster.

## Create a cluster

A `Cluster` holds 2 to 32 VMs. Name the size first, then add the machines:

<!-- needs: link python -->
```python
from bloodbox import Cluster

with Cluster(3) as group:
    api = group.add("api", "python", memory=192)
    group.add("client")
    group.add("worker", "ubuntu")
    api.write("status", "original")

    with api.start_job(["python3", "-m", "http.server", "8080"]):
        api.wait_port(8080)
        with group.foreground("client") as client:
            print(client.exec("wget -qO- http://node1:8080/status")["stdout"])  # => original
```

Each member is a normal `Box`. They know each other as `node1`, `node2` and so on, in the order you added them, and `group.address("api")` returns an address. From three members on, addresses start at `10.77.0.3`. Two members use the addresses of a link and can also use `peer`.

`group.system("db", disk)` adds a [full system](systems.md). Set the address of its `eth0` in the guest. All members can see broadcasts, so keep a cluster in one trust domain. A Docker VM cannot be a member.

### Let the others run

`foreground("client")` runs all other members while you use the client. When you wait for an answer in another VM, make that one the foreground. `group.keep_running("api", "db")` runs only the ones you name.

A write to a socket that has succeeded may still be in the kernel of the sender. Both sides need time to run until the data has arrived.

## Copy a cluster

A template captures memory, disks and even the packets on the network at one moment:

<!-- needs: link python -->
```python
from bloodbox import Cluster

with Cluster(2) as group:
    db = group.add("db")
    group.add("app")
    db.write("rows", "original")

    with group.template() as template, template.branch() as branch:
        branch["db"].write("rows", "migrated")
        print(branch["db"].read("rows"), db.read("rows"))  # => migrated original
```

A copy has a network of its own with the same addresses. `group.fork()` makes a single copy. `template.trained(callback)` [prepares the memory](performance.md#prepare-the-first-command) that a typical request needs in each member.

## Roll back a cluster

`mark`, `rewind` and `unmark` work on the whole group, and `attempt` undoes everything unless you commit:

<!-- needs: link -->
```python
from bloodbox import Cluster

with Cluster(2) as group:
    db = group.add("db")
    app = group.add("app")

    with group.attempt():
        db.write("schema", "2")
        app.write("version", "2")

    print(db.exec("test -e schema")["ok"], app.exec("test -e version")["ok"])  # => False False
```

Before you mark a group, end attempts and terminals in its members, and let only one part of your program manage it.

## Save a cluster

`group.snapshot(name)` saves the group on disk. `ClusterSnapshot` finds and opens it later:

```text
with ClusterSnapshot("example").branch() as restored: ...
```

`ClusterSnapshot.list()`, `info()` and `delete()` manage them. The [requirements of a snapshot](snapshots.md#what-a-snapshot-needs) apply to each member.

From the command line, create a cluster, run a command in a copy while the others are active, and save the result under a new name if it succeeded:

```sh
./bloodbox cluster create integration --node api alpine --node test ubuntu \
  --setup api 'printf ready >status'
./bloodbox cluster run integration test 'printf verified >result' --save accepted
./bloodbox cluster verify accepted
./bloodbox cluster delete accepted
./bloodbox cluster delete integration
```

## Inspect the network

`group.network()` returns addresses, waiting packets and the counters of the switch. The counters of each network card are in the `info()` of its VM.

<!-- nav -->

---

← [Docker in a VM](docker.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Full operating systems](systems.md) →

<!-- /nav -->
