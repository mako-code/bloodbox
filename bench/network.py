#!/usr/bin/env python3
"""Verify private guest links across queue wraps, in both directions.

No TCP or UDP sockets are created on the host. The TCP stream uses ordered,
numbered 64 KiB chunks and is hashed at the receiver. The timing includes
the receiving hash, acknowledgement and any scheduling between VM slices.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

from measure import Box, ROOT, Run, pss, require, timed
from bloodbox import Link

COMMON = '''
import hashlib, json, socket, struct, time
SIZE = 65536
PAYLOAD = bytes(range(256))*255 + bytes(range(248))
def take(sock, n):
    result = sock.recv(n)
    if sock.type == socket.SOCK_DGRAM:
        if len(result)!=n:
            raise ValueError("unexpected datagram size")
        return result
    while len(result) < n:
        chunk = sock.recv(n-len(result))
        if not chunk:
            raise EOFError(len(result))
        result += chunk
    return result

def send(sock, count):
    for i in range(count):
        sock.sendall(struct.pack("!Q", i)+PAYLOAD)
    sock.shutdown(socket.SHUT_WR)

def receive(sock):
    digest, n = hashlib.sha256(), 0
    buf = bytearray(SIZE*4)
    while True:
        got = sock.recv_into(buf)
        if not got:
            return [n, digest.hexdigest()]
        n += got
        digest.update(memoryview(buf)[:got])
'''

SERVER = COMMON + '''
import threading
def udp():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("0.0.0.0", 8090))
        while True:
            data, peer = s.recvfrom(1472)
            s.sendto(data, peer)
threading.Thread(target=udp, daemon=True).start()
with socket.create_server(("0.0.0.0", 8090)) as listener:
    while True:
        s, _ = listener.accept()
        with s:
            op = s.recv(1)
            if not op:
                continue
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            n = struct.unpack("!I", take(s,4))[0]
            if op == b"P":
                s.sendall(json.dumps(receive(s)).encode())
            elif op == b"G":
                send(s, n)
            elif op == b"L":
                for i in range(n):
                    s.sendall(take(s,64))
            else:
                raise ValueError(op)
'''

CLIENT = COMMON + '''
def run(op, count):
    addr = ("peer", 8090)
    with (socket.socket(socket.AF_INET,socket.SOCK_DGRAM) if op=="U" else
          socket.create_connection(addr, timeout=15)) as s:
        s.settimeout(15)
        if op == "U":
            s.connect(addr)
        else:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.sendall(op.encode()+struct.pack("!I",count))
        if op in ("L","U"):
            times=[]
            for i in range(count):
                packet = struct.pack("!Q",i) + PAYLOAD[:56]
                t = time.perf_counter_ns()
                s.sendall(packet)
                if take(s,64)!=packet:
                    raise ValueError("echo mismatch")
                times.append((time.perf_counter_ns()-t)/1000)
            return times
        t = time.perf_counter_ns()
        if op=="P":
            s.settimeout(60)
            send(s,count)
            result=json.loads(s.makefile("rb").read())
        else:
            result=receive(s)
        return result + [(time.perf_counter_ns()-t)/1000]
'''


def evaluate(vm, code):
    result = vm.python(code, timeout_ms=120000, limit=262144)
    require(result["ok"] and not result["stderr"] and not result["stdout_truncated"], result)
    return result["stdout"]


def packets(vm):
    info = vm.info()
    return {k: info[k] for k in ("rx_packets", "tx_packets", "dropped_packets")}


def trial(suite, kernel, args):
    options = dict(kernel=kernel, memory=512 if kernel else 192, cpus=args.cpus)
    expected = hashlib.sha256()
    for i in range(args.mib*16):
        expected.update(struct.pack("!Q", i) + bytes(range(256))*255 + bytes(range(248)))
    expected = [args.mib << 20, expected.hexdigest()]
    samples = {"P": [], "G": []}
    with Link() as pair, Box("python", link=pair.left, **options) as a, \
            Box("python", link=pair.right, **options) as b:
        with a.start_job(["python3", "-u", "-c", SERVER]) as server:
            a.wait_port(8090, timeout_ms=15000)
            for vm in (a,b):
                require(vm.checked("exec", cmd="cat /sys/class/net/eth0/mtu")["stdout"]=="9000\n", "link MTU")
            evaluate(b, CLIENT)
            with a.keep_running(slice_ms=args.slice):
                for op, label in [("L","tcp"), ("U","udp")]:
                    latency = json.loads(evaluate(b, f"print(json.dumps(run('{op}',{args.echo})))"))
                    require(len(latency) == args.echo and min(latency)>0, latency)
                    suite.record(label+"_echo", [dict(rtt_us=t) for t in latency],
                                 **options, bytes=64, slice_ms=args.slice)
                for i in range(args.rounds):
                    for op in ("PG" if i%2 == 0 else "GP"):
                        before = [packets(v) for v in (a,b)]
                        elapsed, text = timed(evaluate, b,
                                              f"print(json.dumps(run('{op}',{args.mib*16})))")
                        result = json.loads(text)
                        require(result[:2]==expected, result)
                        after = [packets(v) for v in (a,b)]
                        delta = [{k: y[k]-x[k] for k in x} for x,y in zip(before, after)]
                        sender, receiver = (delta if op=="G" else delta[::-1])
                        require(receiver["rx_packets"]>=expected[0]//9000, delta)
                        data = dict(call_us=elapsed, stream_us=result[2],
                                    mib_per_s=1e6*args.mib/result[2], sender=sender, receiver=receiver,
                                    sender_pss_kib=pss(a if op=="G" else b),
                                    receiver_pss_kib=pss(b if op=="G" else a))
                        print(op, round(data["mib_per_s"],1), delta, flush=True)
                        samples[op].append(data)
            require(server.poll()["running"], "server exited early")
        for op, label in (("P","push"),("G","pull")):
            suite.record(label, samples[op], **options, bytes=expected[0], sha256=expected[1],
                         slice_ms=args.slice)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=int, default=128, choices=range(1,1025), metavar="N")
    parser.add_argument("--echo", type=int, default=500)
    parser.add_argument("--cpus", type=int, default=2)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--slice", type=int, default=50)
    parser.add_argument("--kernels", nargs="+", choices=["fast","ubuntu"], default=["fast","ubuntu"])
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/network.json")
    args = parser.parse_args()
    require(1<=args.rounds<=100 and 1<=args.echo<=5000 and 1<=args.cpus<=8, "trial sizes")
    artifacts = ["vmlinux-link", "python.sqfs"]
    if "ubuntu" in args.kernels:
        artifacts += ["kernels/ubuntu/vmlinuz", "kernels/ubuntu/initrd"]
    suite = Run(args.output, artifacts, __doc__)
    for kernel in args.kernels:
        trial(suite, None if kernel=="fast" else kernel, args)
    suite.finish()


if __name__ == "__main__":
    main()
