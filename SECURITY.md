# Security and experimental status

> [!WARNING]
> Bloodbox is experimental. The VMM has no independent security audit. The test results describe functional behavior and performance. They cannot establish resistance to guest escapes, denial of service or side channels.

## Where to run it

Use a private development host with a trusted operator, toolchain and images. Keep tenants on separate hosts. Run the Linux controller as an unprivileged user and set host CPU, memory, process and storage limits. Keep the controller and its stdio channels private.

## What a branch inherits

A checkpoint can contain plaintext credentials, private files, running services, unread output and application state. Keep branches, templates and reused sessions within one trust domain. Load only snapshots and disk images whose provenance you trust. Rewinding a VM cannot undo an external request or retract exported data.

## What to expose to an agent

- Give the agent the smallest [MCP tool set](docs/agents.md#model-context-protocol) its task needs. A shell, interpreter or edit check can run arbitrary guest code.
- Keep host lifecycle operations, snapshot publication, storage imports and the full system console under operator control. The optional Docker socket grants root-equivalent access inside its guest.
- Review generated patches and files before applying them to a host. Treat terminal output, logs, filenames and service responses as untrusted.

See the [Linux trust boundaries](docs/design.md#trust-boundaries) and [macOS isolation model](macos/README.md#isolation) for backend details.

- Name as few hosts as possible when a guest needs the [network](docs/network.md). A guest can send data to every host on the list, and a rollback cannot take it back.
- `mitigations="off"` weakens isolation inside one guest. Leave it alone when code in the VM must not read the memory of the guest kernel or of other guest processes.

## Fixed in 0.1.1

A full-system guest with the agent port and two or more vCPUs could write past the end of a host buffer. The VMM checked the length in an invalid reply only once and accepted further fragments before the VM stopped. Every fragment is now checked. Update from 0.1.0 if you run such guests with untrusted code. The new fuzz test covers this path.

After a rewind, a guest could keep using cached address translations from before it. Programs in that guest could crash, or read and write the wrong guest memory. This affected rewinds, trials, savepoint rollbacks and reused session workers. We saw it on AMD hosts under Hyper-V. Other hosts can lack the flush too. Restoring a VM now always clears these translations. Guest memory stays separate from the host and from other VMs.

## Supported versions

Bloodbox is a prerelease. Security fixes go into the latest release and `main`. Older releases do not get updates.

## Reporting a concern

Use [GitHub's private reporting form](https://github.com/mako-code/bloodbox/security/advisories/new) for suspected security issues. Include the commit ID, platform, guest profile, expected behavior and observed impact. If the form is unavailable, contact the maintainer privately. Keep sensitive details out of public issues and pull requests.

Remove credentials, account names, hostnames, private addresses and identifying paths from diagnostics. Never attach live snapshots, memory dumps, guest disks, workspace archives or complete environment listings.
