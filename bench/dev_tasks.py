#!/usr/bin/env python3
"""Compare real interpreter and compiler launches across sandbox runtimes."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import time

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from matrix import artifacts, block_order
from measure import ROOT, digest, require, stats
from run import PROCESS_TOOLS, TOOLS
from task_workload import TOOLS as LANGUAGES

RUNTIMES = ["bloodbox", "bloodbox-dax", *TOOLS[1:]]
KEYS = ["first_task_us", "warm_task_us", "warm_loop_us", "after_loop_pss_kib", "teardown_us"]


def inputs(images, tools):
    files = artifacts(["task-" + im for im in images],
                      ["bloodbox" if t == "bloodbox-dax" else t for t in tools])
    files += ["../bench/" + name for name in
              ("task_runtime.py", "task_workload.py", "dev_tasks.py", "task_image.sh",
               "agent_image.py", "measure.py")]
    if "bloodbox-dax" in tools:
        files += ["vmlinux-direct", "../scripts/direct.sh", *[f"task-{i}-dax.erofs" for i in images]]
    if "firecracker" in tools:
        from firecracker_bench import firecracker
        files.append("../" + str(firecracker().relative_to(ROOT)))
    if "microsandbox" in tools:
        files.extend(f"agent-images/task-{im}.{suffix}" for im in images for suffix in ("ref", "tar"))
        bins = list((ROOT / ".tools/bench/lib").glob("python*/site-packages/microsandbox/_bundled/bin/msb"))
        require(len(bins) == 1, "build the pinned microsandbox SDK first")
        files.append("../" + str(bins[0].relative_to(ROOT)))
    return sorted(set(files))


def run_block(tool, image, block, args):
    python = {
        "microsandbox": ROOT / ".tools/bench/bin/python",
        "boxlite": ROOT / ".tools/boxlite/bin/python",
    }.get(tool, sys.executable)
    argv = [python, "-I", ROOT / "bench/task_runtime.py", "--runtime", tool, "--image", image,
            "--memory", str(args.memory), "--block", str(block), "--boots", str(args.boots // args.blocks),
            "--calls", str(args.calls)]
    return json.loads(subprocess.check_output(argv, cwd=ROOT, timeout=3600))


def samples(blocks, key):
    values = []
    for block in blocks:
        for record in block["samples"]:
            value = record.get(key)
            if value is not None:
                values.extend(value if isinstance(value, list) else [value])
    return values


def validate(record, *, complete):
    tools, images, count = record["tools"], record["images"], record["blocks"]
    require(tools and len(set(tools)) == len(tools) and set(tools) <= set(RUNTIMES),
            "unknown or repeated runtime")
    require(images and len(set(images)) == len(images) and set(images) <= set(LANGUAGES),
            "unknown or repeated workload")
    require(all(type(n) is int and n > 0 for n in (count,record["boots"],record["calls_per_boot"]))
            and not record["boots"] % count, "invalid sample count")
    order = list(block_order(tools, images, count))
    index, identities = {}, {}
    observations = record["observations"]
    if complete:
        require(record["complete"] and len(order) == len(observations), "incomplete comparison")
    require(len(observations) <= len(order), "unexpected extra block")
    for item, expected in zip(observations, order):
        tool, im = item["tool"], item["image"]
        require((item["block"], tool, im) == expected, "measurement order changed")
        require(item["memory_mib"] == (None if tool in PROCESS_TOOLS else record["memory_mib"]),
                "memory request changed")
        require(len(item["samples"]) == record["boots"] // count, "short cold sample")
        require(item["version"] and item["kernel"] and type(item["guest_uid"]) is int and item["guest_uid"] >= 0
                and re.fullmatch(r"[a-f0-9]{64}", item["exe_sha256"]), "missing runtime identity")
        prep = item["preparation"]
        require(not prep["warm_task_us"] and not prep["warm_loop_us"] and
                all(math.isfinite(prep[k]) and prep[k] > 0 for k in ("first_task_us","teardown_us")),
                "invalid image preparation")
        require(identities.setdefault(im, item["exe_sha256"]) == item["exe_sha256"],
                f"toolchain mismatch on {tool} {im}")
        previous = index.setdefault((im, tool), [])
        if previous:
            for field in ("version", "guest_uid", "kernel"):
                require(previous[0][field] == item[field], f"{field} changed on {tool} {im}")
        for sample in item["samples"]:
            if tool not in PROCESS_TOOLS:
                require(type(sample["processes"]) is int and sample["processes"] > 0,
                        "missing process count")
            else:
                require("after_loop_pss_kib" not in sample, "unmeasured process memory")
            loop = sample["warm_loop_us"]
            require(len(loop) == len(sample["warm_task_us"]) == record["calls_per_boot"], "short warm sample")
            require(all(t > w for t, w in zip(loop, sample["warm_task_us"])), "invalid loop timing")
            for key in KEYS:
                if key == "after_loop_pss_kib" and tool in PROCESS_TOOLS:
                    continue
                require(isinstance(sample[key], list) == key.startswith("warm_"),
                        f"unexpected shape for {key}")
                require(all(type(x) in (float,int) and math.isfinite(x) and x > 0 for x in
                            (sample[key] if isinstance(sample[key], list) else [sample[key]])),
                        f"missing or invalid {key}")
        previous.append(item)
    return index


def report(record):
    index = validate(record, complete=True)
    for im in record["images"]:
        print(im, "   median / p95 in milliseconds, memory in MiB")
        titles = ["first task", "warm task", "edit/test loop", "PSS", "teardown"]
        print(f"{'runtime':<18}", " ".join(f"{key:>18}" for key in titles))
        for tool in record["tools"]:
            cells = []
            for key in KEYS:
                raw = samples(index[im, tool], key)
                if raw:
                    scale = 1024 if key.endswith("_kib") else 1000
                    s = stats(raw)
                    cells.append(f"{s['median']/scale:.2f} / {s['p95']/scale:.2f}")
                else:
                    cells.append("—")
            print(f"{tool:<18}", " ".join(f"{v:>18}" for v in cells))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", nargs="+", choices=RUNTIMES, default=RUNTIMES)
    parser.add_argument("--images", nargs="+", choices=LANGUAGES, default=list(LANGUAGES))
    parser.add_argument("--boots", type=int, default=12, help="measured fresh starts per tool and image")
    parser.add_argument("--blocks", type=int, default=4)
    parser.add_argument("--calls", type=int, default=5, help="warm edit and test loops per fresh start")
    parser.add_argument("--memory", type=int, default=256)
    parser.add_argument("--output", type=Path, default=ROOT / "bench/results/developer.json")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.report:
        report(json.loads(args.output.read_bytes()))
        return
    if (not os.getuid() or min(args.blocks, args.boots, args.calls) < 1 or args.boots % args.blocks or
            not 128 <= args.memory <= 4096 or any(len(set(g)) != len(g) for g in (args.tools, args.images))):
        parser.error("run unprivileged, with distinct tools and images, 128..4096 MiB and evenly divided boots")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    partial = args.output.with_suffix(".partial")
    files = inputs(args.images, args.tools)
    record = dict(complete=False, started_utc=datetime.now(timezone.utc).isoformat(),
                  tools=args.tools, images=args.images, blocks=args.blocks, boots=args.boots,
                  calls_per_boot=args.calls, memory_mib=args.memory, cpus_allowed=len(os.sched_getaffinity(0)),
                  cpu=next((s.split(":",1)[1].strip() for s in Path("/proc/cpuinfo").read_text().splitlines()
                            if s.startswith("model name")),platform.machine()),
                  host=platform.release(), sha256=digest(files), observations=[])

    def save():
        partial.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n")

    save()
    for block, tool, im in block_order(args.tools, args.images, args.blocks):
        print(f"Block {block+1}/{args.blocks} {tool} {im}", flush=True)
        started = time.monotonic()
        load = os.getloadavg()
        row = run_block(tool, im, block, args)
        row.update(load=load, wall_seconds=time.monotonic() - started)
        record["observations"].append(row)
        save()
        validate(record, complete=False)
        print("median task ms", statistics.median(samples([row], "first_task_us")) / 1000, flush=True)
    require(digest(files) == record["sha256"], "artifacts changed during measurement")
    record.update(complete=True, finished_utc=datetime.now(timezone.utc).isoformat())
    validate(record, complete=True)
    save()
    partial.replace(args.output)
    report(record)


if __name__ == "__main__":
    main()
