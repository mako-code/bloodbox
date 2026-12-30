#!/usr/bin/env python3
"""Binary tool traffic across a local controller, a KVM and real guest processes.

Use the same VM class, images, echo programs and open-connection behavior for
all variants. Interleave rounds. Measure Python wall time through receipt of
the full payload. Verify every output and both directions' byte counts.
"""
import argparse
from contextlib import ExitStack
import time
from measure import Box, ROOT, Run, pss, require, timed

SERVER = ["python3", "-u", "-c", """
import socket
s = socket.socket()
s.bind(('127.0.0.1',6016))
s.listen()
while True:
    c, _ = s.accept()
    with c:
        while data := c.recv(65536):
            c.sendall(data)
"""]
FRAME = 1 << 18


def echo(connection, data, tcp):
    out = bytearray()
    sent = calls = 0
    end = time.monotonic() + 60
    while len(out) < len(data):
        require(time.monotonic() < end, "echo stalled")
        block = data[sent:sent+FRAME]
        chunk = connection.io(block, wait_ms=250, limit=FRAME)
        require(chunk.accepted <= len(block), "invalid accepted count")
        sent += chunk.accepted
        if tcp:
            require(not (chunk.read_eof or chunk.write_closed), "early guest TCP close")
            out += chunk.data
        else:
            require(chunk.running and not chunk.stderr and not chunk.stdin_closed, "early process exit")
            out += chunk.stdout
        calls += 1
    require(sent == len(data) and out == data, "bad echo")
    return calls


def measure(vm, proc, conn, data):
    row = {}
    if len(data) <= FRAME:
        row["write_us"], r = timed(vm.write, "data", data)
        require(r["ok"], "write failed")
        row["read_us"], got = timed(vm.read, "data", binary=True)
        require(data == got, "readback failed")
        row["exec_us"], result = timed(vm.exec_bytes, ["cat"], stdin=data, limit=FRAME)
        require(result["ok"] and not result["stderr"] and result["stdout"] == data, "exec failed")
    row["put_us"], _ = timed(vm.put, "bulk", data)
    row["get_us"], got = timed(vm.get, "bulk")
    require(got == data, "artifact failed")
    row["pipes_us"], row["pipe_calls"] = timed(echo, proc, data, False)
    row["tcp_us"], row["tcp_calls"] = timed(echo, conn, data, True)
    row["pss_kib"] = pss(vm)
    return row


def profile(report, kernel, sizes, rounds, modes):
    with ExitStack() as stack:
        guests, order = {}, list(modes)
        for mode in modes:
            vm = stack.enter_context(Box("python", memory=384 if kernel else 128, kernel=kernel,
                                         transport="pipe" if mode == "pipe" else "shared"))
            if mode == "json":
                vm._rpc.binary_enabled = False  # keep the same shared channel and ordinary JSON codec
            if mode == "binary":
                require(getattr(vm._rpc, "binary_enabled", False), "requires binary frames")
            stack.enter_context(vm.start_job(SERVER))
            vm.wait_port(6016, timeout_ms=10000)
            # wait_port uses a TCP connection of its own. The server
            # accepts that probe before the long-lived measured stream.
            conn = stack.enter_context(vm.connect(6016))
            proc = stack.enter_context(vm.popen(["cat"]))
            guests[mode] = (vm, proc, conn)
        for size in sizes:
            samples = {m:[] for m in modes}
            for i in range(-1, rounds):
                data = ((bytes([(i+1) % 256]) + bytes(range(256))) * (size//257+1))[:size]
                order = order[1:] + order[:1]
                for mode in order if (i // len(modes)) % 2 == 0 else reversed(order):
                    row = measure(*guests[mode], data)
                    if i >= 0:
                        samples[mode].append(row)
            for mode in modes:
                report.record("binary round trip", samples[mode], kernel=kernel or "fast",
                              mode=mode, size=size, warmups=1)
        sent = sum(sizes) * (rounds+1)
        for vm, proc, conn in guests.values():
            info, = vm.processes()
            tcp, = vm.connections()
            require(info["stdin_bytes"] == info["stdout_bytes"] == tcp["sent"] == tcp["received"] == sent,
                    "byte counters differ")
            require(proc.communicate(max_bytes=0).code == 0, "cat exit")
            conn.shutdown_write()
            require(not conn.recv(), "extra bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--sizes", type=int, nargs="+", default=[32,4096,65536,262144,4 << 20])
    parser.add_argument("--modes", choices=("pipe","json","binary"), nargs="+",
                        default=["pipe","json","binary"])
    parser.add_argument("--stock", action="store_true")
    parser.add_argument("--output", type=str, default=ROOT/"bench/results/transport.json")
    args = parser.parse_args()
    require(args.rounds > 0 and all(0 < n <= 16 << 20 for n in args.sizes), "invalid size or rounds")
    artifacts = ["python.sqfs"]
    if args.stock:
        artifacts.extend(["kernels/ubuntu/initrd", "kernels/ubuntu/vmlinuz"])
    report = Run(args.output, artifacts, __doc__)
    for kernel in ([None,"ubuntu"] if args.stock else [None]):
        profile(report, kernel, args.sizes, args.rounds, args.modes)
    report.finish()


if __name__ == "__main__":
    main()
