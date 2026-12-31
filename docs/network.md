# Network access

<!-- toc -->
- [Allow hosts](#allow-hosts)
  - [Rules](#rules)
- [Inside the guest](#inside-the-guest)
- [The network log](#the-network-log)
- [Forks and rollback](#forks-and-rollback)
- [How it is isolated](#how-it-is-isolated)
<!-- /toc -->

A guest has no network. If a task needs one, you name the hosts it may reach, and HTTP and HTTPS to those hosts work. Everything else stays closed: other hosts, raw TCP, UDP and DNS.

Network access needs Linux and the guest kernel from `make link`.

## Allow hosts

This VM can install Python packages and do nothing else:

<!-- needs: python link network -->
<!-- vm: "python", memory=256, allow_hosts=["pypi.org", "files.pythonhosted.org"] -->
```python
from bloodbox import Box

with Box("python", memory=256, allow_hosts=["pypi.org", "files.pythonhosted.org"]) as vm:
    vm.checked("exec", cmd="python -m pip install --target /tmp/p six", timeout_ms=60000)
    for entry in vm.network_log():
        print(entry["action"], entry["host"])
```

The same on the command line and for a model:

```sh
./bloodbox run --allow pypi.org --allow files.pythonhosted.org --memory 256 python \
  'python -m pip install --target /tmp/p six && ls /tmp/p'
./bloodbox mcp --allow registry.npmjs.org node --tools read,write,exec
```

In JavaScript, the option is `allowHosts: ["pypi.org"]`.

### Rules

| Entry | Allows |
| --- | --- |
| `example.com` | This name on ports 80 and 443 |
| `*.example.com` | Every name below it, but not `example.com` itself |
| `example.com:8443` | Only this port |
| `private:build.internal:8080` | One service that may have a private address |

The host resolves the names. If a name leads to a loopback, private, link-local or reserved address, the connection is refused. A public name can therefore not be used to reach your local network or a cloud metadata service. For an internal service that you do want to expose, use a `private:` entry.

> [!IMPORTANT]
> An allowed host is allowed completely. The guest can send any data to it, and a package registry or storage service may accept uploads. List as few hosts as the task needs.

HTTPS stays encrypted from end to end. The proxy checks the host name of a connection but cannot see the requests inside. A large content delivery network may therefore serve other sites over a connection to an allowed one.

## Inside the guest

`http_proxy`, `https_proxy`, `no_proxy` and `NODE_USE_ENV_PROXY=1` are set. curl, wget, pip, npm, Git over HTTPS, Go, Cargo and recent versions of Node work without any setup. Java ignores these variables and needs its own proxy properties.

DNS lookups in the guest fail, because the proxy resolves the names. Plain HTTP requests with a chunked body are refused.

## The network log

`network_log()` returns every decision of the proxy with its time, action, host, port and byte counts. Paths, headers and contents are never recorded. It also works after the VM has closed.

```sh
./bloodbox run --allow '*.example.com' --network-log decisions.jsonl alpine \
  'wget -qO- https://www.example.com'
```

The log ends at 16 MiB.

## Forks and rollback

- A fork gets its own proxy with the same rules.
- Rewinding or restoring a VM closes its connections. The server on the other side did not go back in time, so an old connection must not continue. In a fork, a program may wait forever on such a connection if it has no timeout.
- A rollback cannot undo what a server has already received.
- A snapshot does not contain the permission. Pass `allow_hosts` again when you open it, or it stays offline.

## How it is isolated

The VM process never gets network access. Its only link is a socket to a separate, unprivileged proxy process, which speaks just enough Ethernet and TCP for this one guest. The guest cannot address anything else. Each VM with a network has its own proxy, which starts and ends with it.

`allow_hosts` cannot be combined with [private links](clusters.md), [Docker](docker.md) or [full systems](systems.md).

<!-- nav -->

---

← [Processes and servers](processes.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Language servers](language-servers.md) →

<!-- /nav -->
