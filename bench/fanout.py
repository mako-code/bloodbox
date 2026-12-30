#!/usr/bin/env python3
"""Check all ordered UDP pairs before and after branching a private VM cluster."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import uuid

from measure import Run, ROOT, require, timed, pss
from bloodbox import Cluster

WORKER = r'''
import socket, select, struct, hashlib
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
udp.bind(("", 9876))
udp.settimeout(15)
others = set(range(len(addresses))) - {me}
def message(i, j, phase):
    header = struct.pack("!III", i, j, phase)
    return header + hashlib.shake_256(header).digest(244)
def send(phase):
    for j in sorted(others):
        data = message(me, j, phase)
        assert udp.sendto(data, (addresses[j], 9876)) == len(data)
def check(phase):
    missing = others.copy()
    while missing:
        data, peer = udp.recvfrom(1024)
        src, dst, tag = struct.unpack("!III",data[:12])
        assert src in missing and dst == me and tag == phase, (src, dst, tag)
        assert peer == (addresses[src], 9876) and data == message(src, me, phase)
        missing.remove(src)
    assert not select.select([udp], [], [], 0)[0], "extra UDP packet"
    print(len(others))
'''


def trial(size, kernel, rounds, save, workers):
    with ExitStack() as storage, ThreadPoolExecutor(max_workers=min(6, size)) as pool:
        def all_nodes(group, source, answer=""):
            def run(i):
                code = source(i) if callable(source) else source
                reply = group[f"node{i}"].checked("python", source=code, timeout_ms=30000)
                require(not reply["stderr"] and reply["stdout"] == answer, reply)
            for _ in pool.map(run, range(size)):
                pass

        def verify(group, phase):
            with group.keep_running(slice_ms=30):
                all_nodes(group, f"check({phase})", f"{size-1}\n")
            state = group.network()
            dropped = state["dropped"]+sum(group[n].info()["dropped_packets"] for n in group.names)
            require(dropped == 0, f"{dropped} dropped frames")
            return dict(checked=size*(size-1), dropped=dropped, delivered=state["forwarded"],
                        group_pss_kib=sum(pss(group[n]) for n in group.names))

        samples = []
        with Cluster(size, workers=workers) as group:
            for i in range(size):
                group.add(f"node{i}", "python", kernel=kernel, memory=256 if kernel else 128)
            addresses = [group.address(n) for n in group.names]
            all_nodes(group, lambda i: f"addresses = {addresses!r}\nme = {i}\n" + WORKER)
            # Resolve ARP and verify the full mesh once. Stop the members
            # before sending a second set with nobody reading at application level.
            with group.keep_running(slice_ms=30):
                all_nodes(group, "send(1)")
            verify(group, 1)
            all_nodes(group, "send(2)")
            mark, state = timed(group.mark)
            capture, seed = timed(group.template)
            storage.enter_context(seed)
            candidates = [("memory", seed)]
            if save:
                write, disk = timed(group.snapshot, "fanout-" + uuid.uuid4().hex)
                storage.callback(disk.delete)
                candidates.append(("disk", disk))
            verify(group, 2)
            for i in range(rounds):
                rewind, _ = timed(group.rewind)
                elapsed, result = timed(verify, group, 2)
                samples.append(dict(origin="rewind", ready_us=rewind, read_us=elapsed, **result))
            group.unmark()
        # A newly transmitted third set must also work in every child
        # after reading the restored packets without duplicates.
        for i in range(rounds):
            for origin, source in candidates[::1 if i%2 == 0 else -1]:
                ready, child = timed(source.branch, workers=workers)
                with child:
                    elapsed, result = timed(verify, child, 2)
                    all_nodes(child, f"send({i+3})")
                    follow = verify(child, i+3)
                    require(follow["checked"] == result["checked"], "short replay")
                    samples.append(dict(origin=origin, ready_us=ready, read_us=elapsed,
                                        followup=follow["checked"], **result))
        return samples, dict(mark_us=mark, template_us=capture, snapshot_us=write if save else None,
                             queued=state["queued_packets"], members=size, workers=workers, bytes_per_datagram=256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[2, 8, 16, 32])
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--kernel", choices=["ubuntu"])
    parser.add_argument("--disk", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    require(all(2 <= n <= 32 for n in args.sizes) and 1 <= args.rounds <= 256, "2-32 VMs and 1-256 rounds")
    extra = ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"] if args.kernel else []
    name = "fanout-ubuntu.json" if args.kernel else "fanout.json"
    files = ["vmlinux-link", "python.sqfs", "../bloodbox.py", "../sdk/cluster.py",
             "../sdk/cluster_store.py", "../sdk/switch.py", "../bench/fanout.py"]
    suite = Run(args.output or ROOT/"bench/results"/name, files+extra, __doc__)
    for n in args.sizes:
        values, settings = trial(n, args.kernel, args.rounds, args.disk, args.workers)
        for key in ("rewind", "memory", "disk"):
            rows = [sample for sample in values if sample["origin"] == key]
            if rows:
                suite.record(f"{n}-{key}", rows, kernel=args.kernel, **settings)
    suite.finish()


if __name__ == "__main__":
    main()
