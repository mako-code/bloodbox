#!/usr/bin/env python3
"""Build a Markdown comparison from a verified run. No guest or benchmark is launched."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics

if __package__:
    from .matrix import block_order, validate
else:
    from matrix import block_order, validate


VM = {
    "bloodbox": "Bloodbox", "cloud-hypervisor": "Cloud Hypervisor",
    "firecracker": "Firecracker", "qemu": "QEMU", "libkrun": "libkrun",
    "boxlite": "BoxLite", "smolvm": "SmolVM", "microsandbox": "microsandbox",
}
LABEL = {**VM, "crun": "crun", "runc": "runc", "gvisor": "gVisor", "bubblewrap": "Bubblewrap"}
STEPS = {
    "cold_us": "Launch", "exec_us": "Shell", "edit_us": "Write + cat",
    "agent_us": "Coding loop", "read_us": "Read", "idle_pss_kib": "Idle PSS",
    "snapshot_us": "Save", "synced_us": "Synced", "restore_us": "Restore",
    "checkpoint_kib": "Stored", "disk_save_us": "Disk save", "disk_restore_us": "Disk restore",
    "cli_exec_us": "CLI shell", "stream_setup_us": "Stream setup",
}
SOURCE = Path(__file__).resolve().parent / "results"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def load(folder):
    run = json.loads((folder / "matrix.json").read_bytes())
    check(run.get("complete") is True, "incomplete run")
    tools, images = run["tools"], run["images"]
    for names, choices in ((tools, LABEL), (images, ("alpine", "ubuntu"))):
        check(names and len(set(names)) == len(names) and all(t in choices for t in names),
              "unexpected or repeated runtime or image")
    blocks = run["blocks"]
    for n in (blocks, run["boots"], run["calls"]):
        check(type(n) is int and n >= 1 and n % blocks == 0, "uneven blocks")
    check(all(type(entry["block"]) is int for entry in run["order"]), "invalid block number")
    actual = [(entry["block"] - 1, entry["tool"], entry["image"]) for entry in run["order"]]
    check(actual == list(block_order(tools, images, blocks)), "unexpected measurement order")
    if "samples_sha256" in run:
        expected = {f"{t}-{i}.json" for t in tools for i in images}
        check(set(run["samples_sha256"]) == expected, "incomplete or unexpected result files")
    rows = {image: {} for image in images}
    for image in images:
        for tool in tools:
            name = f"{tool}-{image}.json"
            raw = (folder / name).read_bytes()
            if "samples_sha256" in run:
                check(hashlib.sha256(raw).hexdigest() == run["samples_sha256"].get(name),
                      f"sample file changed or belongs to another run: {name}")
            row = json.loads(raw)
            validate(row, tool, run["boots"], run["calls"], image=image)
            if tool in VM:
                check(row["memory_mib"] == 64, f"unexpected VM memory request in {name}")
            else:
                check(not ({"idle_pss_kib", "snapshot_us", "synced_us", "restore_us", "read_us"} & row.keys()),
                      f"unexpected measurements for a process adapter in {name}")
            if tool == "smolvm":
                check(len(row["stream_setup_us"]) == blocks and
                      len(row["cli_exec_us"]) == blocks * min(10, run["calls"] // blocks),
                      "incomplete SmolVM stream or CLI trials")
            for key in STEPS.keys() & row.keys():
                check(isinstance(row[key],list) and row[key] and
                      all(type(v) in (float, int) and math.isfinite(v) and v > 0
                                       for v in row[key]), f"invalid {key} in {name}")
            rows[image][tool] = row
    return run, rows


def summary(samples, tail=False):
    return (sorted(samples)[math.ceil(.95 * len(samples)) - 1]
            if tail else statistics.median(samples))


def show(key, values, tail):
    if not values:
        return "—"
    value = summary(values, tail)
    if key.endswith("_kib"):
        return f"{value / 1024:.2f}"
    return f"{value / 1000:.3f}"


def table(rows, keys, tail=False):
    ranked = sorted(rows.items(), key=lambda item: statistics.median(item[1]["cold_us"]))
    selected = [(name, row) for name, row in ranked if any(k in row for k in keys)]
    if not selected:
        return []
    out = ["| Runtime | " + " | ".join(STEPS[k] for k in keys) + " |",
           "| --- |" + " ---: |" * len(keys)]
    for name, row in selected:
        values = [show(k, row.get(k), tail) for k in keys]
        out.append(f"| {LABEL[name]} | " + " | ".join(values) + " |")
    return [*out, ""]


def matched(rows, blocks):
    # Compare against a fixed rival for each metric, chosen by its median over
    # the whole run. Do not select a different winner inside every block.
    if "bloodbox" not in rows:
        return []
    bb = rows["bloodbox"]
    result = []
    for key in list(STEPS)[:10]:
        others = [t for t, r in rows.items() if t in VM and t != "bloodbox" and key in r]
        if key not in bb or not others:
            continue
        best = min(others, key=lambda t: statistics.median(rows[t][key]))
        left, right = bb[key], rows[best][key]
        n = len(left) // blocks
        check(len(left) == len(right) == n * blocks and n > 0, "unbalanced comparison")
        faster = sum(statistics.median(left[i:i+n]) < statistics.median(right[i:i+n])
                     for i in range(0, len(left), n))
        ratio = statistics.median(right) / statistics.median(left)
        result.append(f"| {STEPS[key]} | {LABEL[best]} | {ratio:.2f}× | {faster}/{blocks} |")
    return [] if not result else [
        "| Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |",
        "| --- | --- | ---: | ---: |", *result, "",
    ]


def render(folder):
    run, rows = load(folder)
    blocks = run["blocks"]
    nboots, ncalls = run["boots"], run["calls"]
    out = [
        f"# Local comparison on {run['started_utc'][:10]}", "",
        f"One Linux {run['host']} host with an {run['cpu']} and {run['cpus_allowed']} available CPUs. "
        f"The [run manifest](matrix.json) records the artifact hashes, order and load. "
        f"Each runtime and image has {nboots} fresh launches, {nboots} five-command loops and "
        f"{ncalls} samples per warm operation over {blocks} blocks.", "",
        "Times are in milliseconds. Idle PSS and allocated checkpoint storage are in MiB. "
        "Lower values are better. A dash means no comparable sample. "
        "Launch and restore end at the first checked shell output. "
        "Cold here means a new sandbox with the image already available locally. "
        "See the [method and differences between runtimes](../README.md) before comparing rows.", "",
        "The first tables separate VMs from process and userspace-kernel sandboxes. "
        "Each coding loop creates a script, reads it, checks a failing test, fixes the script and tests again. "
        "All five steps use separate shells. Every output is checked.", "",
    ]
    if "samples_sha256" not in run:
        out += ["This older manifest predates output digests. Sample counts and order were checked.", ""]
    for image, samples in rows.items():
        out += [f"## {image.capitalize()}", ""]
        for is_vm, title in ((True, "Virtual machines"), (False, "Other isolation models")):
            group = {t: r for t, r in samples.items() if (t in VM) == is_vm}
            if not group:
                continue
            keys = ["cold_us", "exec_us", "edit_us", "agent_us"]
            if is_vm:
                keys.extend(["read_us", "idle_pss_kib"])
            out += [f"### {title}", "", "Medians", "", *table(group, keys),
                    "95th percentiles by nearest rank", "", *table(group, keys, True)]
        saved = ["snapshot_us", "synced_us", "restore_us", "checkpoint_kib"]
        if any("snapshot_us" in r for r in samples.values()):
            timing = ""
            if samples.get("bloodbox", {}).get("checkpoint_timing") == "separate":
                timing = ("Bloodbox measures Save with `durable=False` and Synced with the default durable "
                          "save in a separate VM. Restore and Stored use the durable snapshot. ")
            elif "bloodbox" in samples:
                timing = "Bloodbox’s default save already includes those flushes. "
            out += [
                "### Live checkpoints", "",
                "Save ends at the runtime’s acknowledgement. Synced includes file and directory flushes "
                f"where measured. {timing}Restore is checked for live state continuity.", "",
                "Medians", "", *table(samples, saved),
                "95th percentiles by nearest rank", "", *table(samples, saved, True),
            ]
        separate = table(samples, ["disk_save_us", "disk_restore_us", "cli_exec_us", "stream_setup_us"])
        if separate:
            out += [
                "### Separate operations", "",
                "Medians for cold disk recovery and for CLI overhead. Disk restore starts a new kernel. "
                "The primary SmolVM shell samples use an established stream.", "", *separate,
            ]
        differences = matched(samples, blocks)
        if differences:
            out += [
                "### Block comparisons", "",
                "A ratio above 1 favors Bloodbox. The rival for each row has the lowest overall median "
                "among the other measured VMs with that operation. The final column compares the two "
                "medians within each rotating block. Ties count for neither runtime. "
                "These counts describe variability on this host and do not establish statistical significance.",
                "", *differences,
            ]
    out += ["## Runtime builds and samples", "",
            "| Runtime | " + " | ".join(i.capitalize() for i in rows) + " |",
            "| --- |" + " --- |" * len(rows)]
    for tool in run["tools"]:
        links = [f"[{group[tool]['version']}]({tool}-{image}.json)" for image, group in rows.items()]
        out.append(f"| {LABEL[tool]} | " + " | ".join(links) + " |")
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=SOURCE)
    parser.add_argument("--write", action="store_true", help="write overview.md beside the raw results")
    parser.add_argument("--check", action="store_true", help="compare overview.md to fresh output")
    args = parser.parse_args()
    if args.check and args.write:
        parser.error("select either --write or --check")
    report = render(args.results)
    target = args.results / "overview.md"
    if args.check:
        check(target.read_text() == report, "outdated report")
    elif args.write:
        tmp = target.with_suffix(".partial")
        tmp.write_text(report)
        tmp.replace(target)
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
