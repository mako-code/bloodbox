"""Interleave blocks so each VM sees different positions and times in the run."""
from pathlib import Path
import hashlib
import math
import os
import json
import platform
import statistics
import tempfile
import time

if __package__:
    from .measure import ROOT, digest, now, require
else:
    from measure import ROOT, digest, now, require


def block_order(tools, images, blocks):
    for index in range(blocks):
        # Rotate and reverse to limit directional bias. Both image orders occur.
        start = (index//2 * max(1, len(tools)//blocks)) % len(tools)
        order = tools[start:] + tools[:start]
        if index % 2:
            order = order[::-1]
        for i, tool in enumerate(order):
            for image in images[::1 if (i + index//2) % 2 == 0 else -1]:
                yield index, tool, image


def validate(data, tool, boots, calls, *, image=None):
    if image is not None:
        expected = ({"alpine": "alpine:3.25", "ubuntu": "ubuntu:24.04"}[image]
                    if tool == "microsandbox" else image)
        require(data["image"] == expected, f"{tool} used the wrong image for {image}")
    required = {"cold_us": boots, "agent_us": boots, "exec_us": calls, "edit_us": calls}
    if tool in {"bloodbox", "firecracker", "qemu", "cloud-hypervisor", "microsandbox", "libkrun"}:
        required.update(read_us=calls, idle_pss_kib=boots)
        if tool != "libkrun":
            required.update(snapshot_us=boots, restore_us=boots)
            if tool != "microsandbox":
                required.update(synced_us=boots, checkpoint_kib=boots)
    if tool in {"smolvm", "boxlite"}:
        required.update(idle_pss_kib=boots, guest_memtotal_kib=boots, vmm_processes=boots)
        if tool == "smolvm":
            required.update(snapshot_us=boots, restore_us=boots)
        else:
            require(not ({"snapshot_us", "restore_us"} & data.keys()),
                    "a disk restore cannot stand in for live state")
            required.update(disk_save_us=boots, disk_restore_us=boots)
    require(data["tool"] == tool and data["version"], "unexpected tool identity")
    for key, count in required.items():
        values = data.get(key, [])
        require(len(values) == count and all(math.isfinite(x) and x > 0 for x in values),
                f"{tool} missing or invalid {key}")
    if "checkpoint_timing" in data:
        # These durations come from independent first saves, not successive
        # timestamps in a single capture.
        require(tool == "bloodbox" and data["checkpoint_timing"] == "separate",
                "unexpected checkpoint timing mode")
    elif "synced_us" in data:
        require(all(a >= b for a,b in zip(data["synced_us"],data["snapshot_us"])),
                "sync cannot finish before capture")


def aggregate(blocks):
    result = {}
    for key, first in blocks[0].items():
        values = [b[key] for b in blocks]
        if isinstance(first, list):
            result[key] = [v for group in values for v in group]
        elif key in ("pool8_pss_kib_per_vm", "parked_pss_kib"):
            result[key] = statistics.median(values)
            result[key + "_blocks"] = values
        elif key == "pss_kib":
            result[key] = statistics.median(v for b in blocks for v in b["idle_pss_kib"])
        elif key == "reflink":
            result[key] = all(values)
            result["reflink_blocks"] = values
        else:
            require(all(v == first for v in values), f"{key} changed between blocks")
            result[key] = first
    return result


def artifacts(images, tools):
    files = [f"{i}.sqfs" for i in images]
    if "bloodbox" in tools:
        files += ["bloodbox", "initrd", "libbbchannel.so", "../bloodbox.py"]
        if (ROOT/"build/kernel-text").exists():
            files.append("kernel-text")
        files.extend("../sdk/" + file.name for file in sorted((ROOT/"sdk").glob("*.py")))
    if set(tools) & {"bloodbox", "libkrun", "firecracker", "qemu"}:
        files.append("vmlinux")
    if "cloud-hypervisor" in tools:
        files += ["vmlinux-pci", "../.tools/ch/v55.0"]
    if "libkrun" in tools:
        files += ["bb-krun", "../.tools/libkrun/target/release/libkrun.so"]
    if "gvisor" in tools:
        files += ["../.tools/gvisor/runsc"]
    if "boxlite" in tools or "smolvm" in tools:
        files += ["../bench/agent_image.py", "../bench/agent_vms.py"]
    if "boxlite" in tools:
        files += ["../bench/boxlite.lock"]
        modules = list((ROOT/".tools/boxlite").glob("lib/python*/site-packages/boxlite/boxlite.*.so"))
        require(len(modules) == 1, "build the pinned BoxLite benchmark environment first")
        files += ["../" + str(modules[0].relative_to(ROOT))]
        for image in images:
            folder = ROOT / "build/agent-images" / image
            files.extend(str(p.relative_to(ROOT / "build")) for p in sorted(folder.rglob("*"))
                         if p.is_file())
    if "smolvm" in tools:
        prefix = "../.tools/smolvm/smolvm-1.47.1-linux-x86_64/"
        files += ["../bench/smolvm.sh", prefix.rstrip("/") + ".tar.gz"]
        files.extend(prefix + f for f in ("smolvm", "smolvm-bin", "lib/libkrun.so", "lib/libkrunfw.so"))
        files.extend(f"agent-images/{i}.tar" for i in images)
    files += ["../bench/" + f for f in ("run.py", "matrix.py", "firecracker_bench.py",
              "firecracker_init.c", "microsandbox_bench.py", "checkpoints.py", "workload.py")]
    return files


def measure_matrix(args, benchmark):
    blocks = args.blocks
    images, tools = args.images, args.tools
    runs = {(t, i): [] for t in tools for i in images}
    before = digest(artifacts(images, tools))
    cpus = [s for s in Path("/proc/cpuinfo").read_text().splitlines() if s.startswith("model name")]
    record = dict(started_utc=now(), host=platform.release(), cpu=cpus[0].split(": ",1)[-1],
                  cpus_allowed=len(os.sched_getaffinity(0)), python=platform.python_version(),
                  boots=args.boots, calls=args.calls, blocks=blocks, tools=tools, images=images,
                  sha256=before, order=[])
    folder = Path(tempfile.mkdtemp(prefix="matrix-",dir=ROOT/"build"))
    print(f"Saving blocks in {folder}",flush=True)
    for index, tool, image in block_order(tools, images, blocks):
        boots = args.boots // blocks
        calls = args.calls // blocks
        desc = dict(block=index+1, tool=tool, image=image, utc=now(), load=os.getloadavg())
        print(f"Block {index+1}/{blocks} {tool} {image}",flush=True)
        started = time.monotonic()
        row = benchmark(tool, image, boots, calls)
        validate(row, tool, boots, calls, image=image)
        runs[tool,image].append(row)
        desc["seconds"] = round(time.monotonic()-started,3)
        record["order"].append(desc)
        (folder/f"{index+1}-{tool}-{image}.json").write_text(json.dumps(row)+"\n")
        (folder/"matrix.json").write_text(json.dumps(record,indent=2)+"\n")
    require(before == digest(artifacts(images, tools)), "matrix inputs changed during measurement")
    for (tool,image), samples in runs.items():
        data = aggregate(samples)
        validate(data, tool, args.boots, args.calls, image=image)
        (folder/f"{tool}-{image}.json").write_text(json.dumps(data)+"\n")
    record.update(finished_utc=now(), complete=True, samples_sha256={
        f"{tool}-{image}.json": hashlib.sha256((folder / f"{tool}-{image}.json").read_bytes()).hexdigest()
        for tool, image in runs
    })
    (folder/"matrix.json").write_text(json.dumps(record,indent=2)+"\n")
    # Keep successful previous runs intact on a failure.
    for name in [*(f"{t}-{i}.json" for t,i in runs), "matrix.json"]:
        destination = args.results / name
        temp = destination.with_suffix(".partial")
        temp.write_bytes((folder/name).read_bytes())
        temp.replace(destination)
