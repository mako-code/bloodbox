# Network access

[← Bloodbox](../README.md) · [Agent API](agents.md) · [Trust boundaries](design.md#trust-boundaries)

A guest has no network unless the operator names the hosts it may reach. With a list, HTTP and HTTPS to those hosts work through a proxy on the host. Everything else stays closed: other hosts, raw TCP, UDP and DNS. Linux only.

Build the network kernel once with `make link`, and the language images with `make dev-images`.

```sh
./bloodbox run --allow pypi.org --allow files.pythonhosted.org --memory 256 python \
  'python -m pip install --target /tmp/p six && ls /tmp/p'
./bloodbox run --allow '*.example.com' --network-log decisions.jsonl alpine 'wget -qO- https://www.example.com'
./bloodbox mcp --allow registry.npmjs.org node --tools read,write,exec
```

```python
from bloodbox import Box

with Box("python", memory=256, allow_hosts=["pypi.org", "files.pythonhosted.org"]) as vm:
    vm.checked("exec", cmd="python -m pip install --target /tmp/p six", timeout_ms=60000)
    for entry in vm.network_log():
        print(entry)
```

JavaScript takes `allowHosts: ["pypi.org"]`.

## Rules

| Entry | Permits |
| --- | --- |
| `example.com` | This name on ports 80 and 443 |
| `*.example.com` | Every name below it, without `example.com` itself |
| `example.com:8443` | Only this port |
| `private:build.internal:8080` | One named service that may resolve to a private address |

Names are resolved on the host. A name that resolves to a loopback, private, link-local or otherwise reserved address is refused, so a public name cannot lead into the local network or to a cloud metadata service. Use a `private:` entry for one internal service that you mean to expose.

An allowed host is allowed completely. A guest can send it any data, and a package registry or storage service may accept uploads. HTTPS stays encrypted end to end. The proxy sees and checks the host name of a tunnel, not the requests inside it. A shared front end such as a large CDN may therefore serve other sites over a tunnel opened for an allowed one. List as few hosts as the task needs.

## Inside the guest

`http_proxy`, `https_proxy` and `no_proxy` are set in both cases, plus `NODE_USE_ENV_PROXY=1`. Tools that honour them need no setup: curl, wget, pip, npm, Git over HTTPS, Go, Cargo and recent Node versions. Java ignores these variables and needs its own proxy properties. Guest DNS lookups fail. Plain HTTP requests with a chunked body are refused.

## The log

`vm.network_log()` in Python or `--network-log FILE` on the command line records each decision with its host, port, result and byte counts. Paths, headers and contents are never recorded. The log stops at 16 MiB. The Python method also works after the VM has closed.

## Forks, rollback and checkpoints

- A fork gets a proxy of its own with the same rules.
- Rewinding, rolling back or restoring closes every open connection. A remote server cannot be rewound, so the old streams must not continue. In a fork, a program that waits on an old connection without a timeout may keep waiting. Use client timeouts.
- Rollback never undoes what a remote server has already received.
- A saved checkpoint does not contain permission. Pass `allow_hosts` to `Snapshot.branch()` again, or the restored guest stays offline.

## How it is separated

The VM process never gets network access. Its only link is one socket to a separate, unprivileged proxy process, which speaks just enough Ethernet and TCP for one guest address. The guest cannot address anything but that proxy. Each networked VM has one such Python process. It starts in parallel with the VM and ends with it.

`allow_hosts` cannot be combined with private links, Docker or full-system guests.
