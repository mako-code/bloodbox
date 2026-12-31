---
layout: page
title: Bloodbox
titleTemplate: Experimental microVM sandbox written in Blood
editLink: false
sidebar: false
---

<div class="home vp-doc">

<div class="hero">
<ThemeImage name="logo" alt="Bloodbox" />

# Experimental microVM sandbox written in Blood

<p class="lead">Give a coding agent a computer of its own. Copy the machine while it runs, try something in the copy, and undo it.</p>

<div class="buttons">
<a class="button main" href="/bloodbox/quickstart">Quickstart</a>
<a class="button" href="/bloodbox/documentation">Documentation</a>
<a class="button" href="https://github.com/mako-code/bloodbox">GitHub</a>
</div>
</div>

<ThemeImage name="session" alt="A Python session. A variable in a fork of a virtual machine becomes 42 while the original keeps 41. A trial deletes all files, and afterwards they are still there." />

<div class="grid">
<a href="/bloodbox/design#trust-boundaries"><strong>A kernel of its own</strong><span>Every sandbox is a virtual machine on KVM or Apple's Hypervisor.framework.</span></a>
<a href="/bloodbox/forks"><strong>Fork a running machine</strong><span>Copy files, memory and processes. Unchanged memory is shared.</span></a>
<a href="/bloodbox/rollback"><strong>Undo anything</strong><span>Trials, nested savepoints and edits that only stay if a test passes.</span></a>
<a href="/bloodbox/mcp"><strong>Ready for agents</strong><span>An MCP server with 41 tools, and clients for Python, Node and Bun.</span></a>
<a href="/bloodbox/network"><strong>Closed network</strong><span>A guest reaches only the hosts you name. Every decision is logged.</span></a>
<a href="/bloodbox/remember"><strong>Remembered commands</strong><span>Skip an install or build that already ran, and continue from its result.</span></a>
</div>

## Copies instead of clean-up

Prepare a machine once. Then let every attempt start from the same point, and keep only the one that works.

<ThemeImage name="branches" alt="A virtual machine is prepared and saved as a snapshot. Two forks try different fixes, one passes its tests and one is discarded. A trial is undone. The original machine continues unchanged." />

## Measured, with the raw data

Medians with Alpine on one AMD EPYC 7763 host, 31 December 2026, v0.1.10. Lower is better.

<ThemeImage name="benchmarks" alt="Median values with Alpine. Launch in milliseconds: Bloodbox 25, Cloud Hypervisor 169, QEMU 205, Firecracker 394, libkrun 370. Idle memory in MiB: 16, 34, 62, 22, 21. Coding loop in milliseconds: 4.9, 5.1, 5.8, 6.7, 7.4." />

**Launch does not compare the same work.** Bloodbox starts from a saved boot state, while the others boot a kernel. Without that state, a Bloodbox boot took 112 ms in a short test on the same day. See [all eight VM runtimes](https://github.com/mako-code/bloodbox/blob/main/bench/results/overview.md) and the [method](https://github.com/mako-code/bloodbox/blob/main/bench/README.md).

<div class="note">

> [!WARNING]
> **Experimental software.** Bloodbox has no independent security audit. Use it on a private machine with images you trust, and read the [security notes](https://github.com/mako-code/bloodbox/blob/main/SECURITY.md) before you run unfamiliar code.

</div>

</div>
