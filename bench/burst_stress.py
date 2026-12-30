#!/usr/bin/env python3
"""Verify exact-once file handoffs across deadline gaps, marks, forks, pauses and idle periods."""
import argparse
from pathlib import Path
import random
import time

from measure import Box, ROOT, Run, pss, require


def ticks(pid):
    return sum(map(int, Path(f"/proc/{pid}/stat").read_text().split()[13:15]))


def exercise(vm, delay, pairs, cycles, seed):
    pid = vm.process.pid
    rng = random.Random(seed)
    sample = "π\x00\r\n"
    vm.checked("exec", cmd="printf before >item")
    require(vm.info()["burst_us"] == delay, "handoff configuration")
    require(vm.read("item") == "before", "initial file")
    stats = vm.metrics()["vcpu"]
    before = len(list(Path(f"/proc/{pid}/fd").iterdir()))
    records = []
    for cycle in range(cycles):
        vm.mark()
        start = time.monotonic_ns()
        delayed = 0
        for i in range(pairs):
            payload = f"{cycle}:{i}:{rng.getrandbits(64)}:" + sample * (1 if i%31 else rng.randrange(2000))
            vm.write("item", payload)
            if not rng.randrange(5):
                # Vary when the second request arrives relative to the guest's
                # timeout. The experiment also covers caller preemption.
                gap = rng.randrange(2*delay+1)
                until = time.perf_counter_ns() + 1000*gap
                while time.perf_counter_ns() < until:
                    pass
                delayed += 1
            actual = vm.read("item")
            require(actual == payload, f"stale or reordered response at {cycle}/{i}")
        took = (time.monotonic_ns()-start)/1000
        vm.pause()
        require(not vm.call("ping")["ok"], "paused call accepted")
        vm.resume()
        require(vm.read("item") == payload, "pause changed the file")
        with vm.fork(storage="memory" if cycle%2 else "file") as child:
            require(child.read("item") == payload, "fork did not capture the last write")
            child.write("item", "isolated")
            require(child.read("item") == "isolated" and vm.read("item") == payload, "fork COW")
        vm.rewind()
        require(vm.read("item") == "before", "wrong restored file")
        vm.unmark()
        batch = [dict(op="read", path="item")]*128
        responses = vm.batch(batch)
        require(len(responses) == len(batch) and all(
            r["ok"] and r["stdout"] == "before" for r in responses), "host pipeline")
        vm.write("item", "before")
        # No controller traffic until both readings have completed.
        time.sleep(.025)
        a = ticks(pid)
        time.sleep(.1)
        idle = ticks(pid)-a
        require(idle == 0, "busy while idle")
        more = vm.metrics()["vcpu"]
        fds = len(list(Path(f"/proc/{pid}/fd").iterdir()))
        require(before == fds, f"VM descriptors changed: {before} to {fds}")
        records.append(dict(cycle=cycle, pairs=pairs, delayed=delayed, pair_loop_us=took,
                            io_exits=more["io_exits"] - stats["io_exits"],
                            idle_ticks=idle, descriptors=fds, pss_kib=pss(vm)))
        stats = more
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", default=["alpine","ubuntu"])
    parser.add_argument("--intervals", nargs="+", type=int, default=[8,64,128])
    parser.add_argument("--pairs", type=int, default=2048, help="write/read pairs per cycle")
    parser.add_argument("--cycles", type=int, default=8)
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/burst-stress.json")
    args = parser.parse_args()
    if min(args.cycles, args.pairs, *args.intervals) < 1 or max(args.intervals) > 128:
        parser.error("use positive counts and waits in 1..128 microseconds")
    run = Run(args.output, ["../bench/burst_stress.py","../bloodbox.py","../sdk/channel.py",
                            *[image+".sqfs" for image in args.images]], __doc__)
    for image in args.images:
        for interval in args.intervals:
            with Box(image, burst_us=interval, transport="shared") as vm:
                data = exercise(vm, interval, args.pairs, args.cycles, 183617+interval)
            run.record("handoff", data, image=image, burst_us=interval, seed=183617+interval)
    run.finish()


if __name__ == "__main__":
    main()
