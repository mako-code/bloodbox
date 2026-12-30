#!/usr/bin/env python3
"""Check a completed developer run and render a self-contained Markdown comparison."""
import argparse
import json
from pathlib import Path
import statistics

if __package__:
    from .dev_tasks import KEYS, PROCESS_TOOLS, samples, validate
    from .report import LABEL, check, show, summary
else:
    from dev_tasks import KEYS, PROCESS_TOOLS, samples, validate
    from report import LABEL, check, show, summary


SOURCE = Path(__file__).resolve().parent / "results/developer.json"
TOOLS = {**LABEL, "bloodbox-dax":"Bloodbox DAX"}
LANGUAGES = {"python":"Python", "node":"Node.js", "gcc":"GCC"}
METRICS = dict(zip(KEYS, ("First task", "Warm task", "Edit and test", "PSS", "Teardown"), strict=True))


def cell(value):
    return str(value).replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def table(group, keys):
    rows = ["| Runtime | " + " | ".join(METRICS[k] for k in keys) + " |",
            "| --- |" + " ---: |" * len(keys)]
    for name in sorted(group, key=lambda t: summary(samples(group[t], "first_task_us"))):
        values = []
        for key in keys:
            data = samples(group[name], key)
            values.append(" / ".join(show(key, data, flag) for flag in (False,True)))
        rows.append(f"| {TOOLS[name]} | " + " | ".join(values) + " |")
    return [*rows,""]


def matched(group):
    versions = [t for t in ("bloodbox", "bloodbox-dax") if t in group]
    rivals = [t for t in group if t not in versions]
    if not versions or not rivals:
        return []
    rows = ["### Block comparisons", "",
            "| Bloodbox profile | Measure | Lowest other VM median | Other ÷ Bloodbox | Blocks favoring Bloodbox |",
            "| --- | --- | --- | ---: | ---: |"]
    for k in KEYS:
        other = min(rivals, key=lambda t: summary(samples(group[t], k)))
        right = group[other]
        for version in versions:
            left = group[version]
            wins = sum(summary(samples([a], k)) < summary(samples([b], k))
                       for a,b in zip(left, right, strict=True))
            ratio = statistics.median(samples(right,k)) / statistics.median(samples(left,k))
            rows.append(f"| {TOOLS[version]} | {METRICS[k]} | {TOOLS[other]} "
                        f"| {ratio:.2f}× | {wins}/{len(left)} |")
    return [*rows, ""]


def render(path):
    record = json.loads(path.read_bytes())
    check(record.get("complete") is True, "incomplete run")
    index = validate(record,complete=True)
    boots, calls, blocks = (record[k] for k in ("boots","calls_per_boot","blocks"))
    machine = cell(record.get("cpu", "CPU model unavailable"))
    out = [
        f"# Developer tasks on {record['started_utc'][:10]}", "",
        f"Linux {cell(record['host'])}, {machine}, {record['cpus_allowed']} available CPUs. "
        f"Each VM requests one vCPU and {record['memory_mib']} MiB. "
        f"Each configuration has {boots} fresh launches and {boots*calls} checked warm repair loops "
        f"in {blocks} blocks. [Raw observations]({path.name}) include image preparation and input hashes. "
        "[Method and runtime differences](../README.md#developer-workloads) apply to all tables.", "",
        "Each entry is the **median / p95** by nearest rank. Times are milliseconds. "
        "PSS is in MiB after the last repair loop. Smaller values are better. The first task "
        "starts a new sandbox and runs the original program through checked output. "
        "A warm task measures the same first step in an existing session. "
        "Edit and test includes that step plus source verification, the fix and two passing tests. "
        "Teardown is measured separately. Initial image preparation is excluded.", "",
        "Each ratio compares a fixed Bloodbox profile to the lowest median among other VMs for that measure. "
        "Above 1 favors Bloodbox. The block column counts strict wins across the alternating orders. "
        "These descriptive values do not measure statistical significance.", "",
    ]
    for language in record["images"]:
        group = {tool:index[language,tool] for tool in record["tools"]}
        vms = {t:g for t,g in group.items() if t not in PROCESS_TOOLS}
        processes = {t:g for t,g in group.items() if t in PROCESS_TOOLS}
        sha = next(iter(group.values()))[0]["exe_sha256"]
        out += [f"## {LANGUAGES[language]}", "",
                f"Every measured session reported executable SHA-256 `{sha}`.", ""]
        if vms:
            out += ["### Virtual machines", "", *table(vms,KEYS)]
        if processes:
            out += ["### Other isolation models", "",
                    *table(processes,[k for k in KEYS if k != "after_loop_pss_kib"])]
        out += matched(vms)
        out += ["### Runtime details", "",
                "Preparation is the median first-task time of the extra unmeasured launch in each block. "
                "It can include layer setup inside the runtime. Archive construction and image imports "
                "performed ahead of this launch are outside this interval.", "",
                "| Runtime | Version | Kernel reported in sandbox | UID | Preparation (ms) |",
                "| --- | --- | --- | ---: | ---: |"]
        for name,rows in group.items():
            first = rows[0]
            prep = [r["preparation"]["first_task_us"] for r in rows]
            out.append(f"| {TOOLS[name]} | {cell(first['version'])} | {cell(first['kernel'])} "
                       f"| {first['guest_uid']} | {summary(prep)/1000:.3f} |")
        out.append("")
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=SOURCE)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write",action="store_true")
    mode.add_argument("--check",action="store_true")
    args = parser.parse_args()
    output = render(args.input)
    destination = args.input.with_suffix(".md")
    if args.check:
        check(destination.read_text() == output, "outdated developer report")
    elif args.write:
        temp = destination.with_suffix(".md.partial")
        temp.write_text(output)
        temp.replace(destination)
    else:
        print(output,end="")


if __name__ == "__main__":
    main()
