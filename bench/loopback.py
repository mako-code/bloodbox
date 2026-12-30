#!/usr/bin/env python3
"""Measure agent TCP on guest 127.0.0.1 with a live Python server.

Each sample uses one VM. Timings follow a checked warmup and exclude boot,
server start and connection establishment except in the one-shot test.
A split exchange uses two one-byte sends and two separate server sends.
The server keeps its ordinary socket options. Compare two trusted guest
initrds in alternating order without replacing any installed file.
"""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import statistics

from launch import version
from measure import Box, ROOT, Run, pss, require, timed
import bloodbox


PORT = 21614
SERVER = r"""
import socket, sys
block = bytes(range(256)) * (int(sys.argv[1]) * 4096)
with socket.socket() as s:
    s.bind(("127.0.0.1", int(sys.argv[2])))
    s.listen(8)
    while True:
        c, _ = s.accept()
        with c:
            op = c.recv(1)
            if op == b"U":
                cur = 0
                while cur < len(block):
                    data = c.recv(min(len(block)-cur, 1<<16))
                    if not data or data != block[cur:cur+len(data)]:
                        raise ValueError("short or corrupt upload")
                    cur += len(data)
                c.sendall(b"ok")
            elif op == b"D":
                c.sendall(block)
            elif op == b"S":
                while b := c.recv(1):
                    if b != b"x" or c.recv(1) != b"y":
                        raise ValueError("unexpected record")
                    c.sendall(b"y")
                    c.sendall(b"x")
            elif op == b"E":
                while b := c.recv(65536):
                    c.sendall(b)
"""


def exchange(c):
    c.sendall(b"z")
    require(c.readexactly(1) == b"z", "echo")


def split(c):
    c.sendall(b"x")
    c.sendall(b"y")
    require(c.readexactly(2) == b"yx", "split")


def probe(path, cpus, args):
    old = bloodbox.ROOT
    bloodbox.ROOT = path
    try:
        block = bytes(range(256)) * (args.mib * 4096)
        cmd = ["python3","-B","-c",SERVER,str(args.mib),str(PORT)]
        rows = {}
        with Box("python", cpus=cpus, memory=192) as vm, vm.popen(cmd):
            vm.wait_port(PORT, timeout_ms=10000)
            for name, mode, action in [("echo",b"E",exchange), ("split",b"S",split)]:
                with vm.connect(PORT) as sock:
                    sock.sendall(mode)
                    action(sock)
                    cpu = vm.metrics()["cpu_us"]
                    samples = [timed(action, sock)[0] for _ in range(args.calls)]
                    rows[name+"_cpu_us"] = (vm.metrics()["cpu_us"]-cpu)/len(samples)
                    rows[name+"_us"] = statistics.median(samples)
                    rows[name+"_raw"] = samples
            samples = []
            for _ in range(args.calls):
                t, r = timed(vm.tcp_bytes, PORT, b"Ez")
                require(r["ok"] and r["stdout"] == b"z" and not r["stdout_truncated"], r)
                samples.append(t)
            rows.update(oneshot_us=statistics.median(samples), oneshot_raw=samples)
            with vm.connect(PORT) as c:
                def upload():
                    c.sendall(b"U")
                    require(c.sendall(block) == len(block) and c.readexactly(2) == b"ok", "upload")
                t, _ = timed(upload)
                rows["send_mib_per_s"] = args.mib * 1e6 / t
            with vm.connect(PORT) as c:
                def download():
                    c.sendall(b"D")
                    require(c.readexactly(len(block)) == block, "download")
                t, _ = timed(download)
                rows["recv_mib_per_s"] = args.mib * 1e6 / t
            require(vm.connections() == [], "leaked connection")
            rows["pss_kib"] = pss(vm)
            return rows
    finally:
        bloodbox.ROOT = old


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--calls", type=int, default=24)
    parser.add_argument("--mib", type=int, default=4)
    parser.add_argument("--cpus", type=int, nargs="+", default=[1,4])
    parser.add_argument("--baseline-initrd", help="trusted older initrd under build/")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/loopback.json")
    args = parser.parse_args()
    if not (1 <= args.calls <= 1024 and 1 <= args.rounds <= 256 and 1 <= args.mib <= 32
            and all(1 <= i <= 32 for i in args.cpus) and len(set(args.cpus)) == len(args.cpus)):
        parser.error("use 1–1024 calls, 1–256 rounds, 1–32 MiB and distinct vCPU counts from 1–32")
    images = ["initrd"]
    if args.baseline_initrd:
        base = args.baseline_initrd
        if Path(base).name != base or base in ("initrd", ".", ".."):
            parser.error("choose a separate trusted build filename")
        images.append(base)
    common = ["python.sqfs","libbbchannel.so","vmlinux"]
    if max(args.cpus) > 1:
        common.append("vmlinux-smp")
    report = Run(args.output,common+images+["../bench/loopback.py","../bloodbox.py","../sdk/streams.py"],__doc__)
    with ExitStack() as stack:
        paths = {i:stack.enter_context(version("bloodbox",common)) for i in images}
        for name, path in paths.items():
            os.link(ROOT/"build"/name, path/"build/initrd")
        for cpus in args.cpus:
            samples = {i:[] for i in images}
            for n in range(args.rounds):
                for i, name in enumerate(images if n%2 == 0 else images[::-1]):
                    row = probe(paths[name],cpus,args)
                    samples[name].append(dict(row, round=n, order=i))
            for name, rows in samples.items():
                report.record("tcp", rows, initrd=name, cpus=cpus, calls=args.calls, payload_mib=args.mib)
    report.finish()


if __name__ == "__main__":
    main()
