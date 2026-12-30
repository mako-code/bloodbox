"""Simultaneous idle guests with an independent file and verified random value per VM.

Each process runs the same shell and file steps. 'fresh' starts a new kernel.
'shared-code' starts a new kernel then issues trim(share_kernel=True).
'branch' launches a separate VM from the same sealed, pre-booted checkpoint.
The creator exits before any branch. Preparation and trimming are timed.
Per-process PSS divides mapped pages. It omits unreferenced backing pages and
host kernel costs. To obtain an additional whole-group reading, run in a
dedicated cgroup v2 scope with --cgroup. This includes the Python harness.
"""
import argparse
import os
from contextlib import ExitStack
from pathlib import Path
import time
import uuid

from measure import Box, ROOT, Run, guest, require, timed


def memory(vm):
    rows = Path(f"/proc/{vm.process.pid}/smaps_rollup").read_text().splitlines()[1:]
    m = {r.split(":")[0]:int(r.split()[1]) for r in rows}
    return dict(pss_kib=m["Pss"],private_kib=m["Private_Clean"] + m["Private_Dirty"],
                rss_kib=m["Rss"],anon_kib=m["Anonymous"])


def cpu(vm):
    return sum(map(int, Path(f"/proc/{vm.process.pid}/stat").read_text().split()[13:15]))


def group():
    name = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                if line.startswith("0::"))
    path = Path("/sys/fs/cgroup") / name.lstrip("/")
    if not name or name == "/" or ".." in path.parts:
        raise RuntimeError("run in a dedicated cgroup v2 scope")
    total = int((path/"memory.current").read_text())
    stats = dict(r.split() for r in (path/"memory.stat").read_text().splitlines())
    return dict(total=total, **{k:int(stats[k]) for k in ("anon","file","kernel","shmem")})


def sample(report, image, mode, count, observe_group):
    rows, guests = [], []
    ids, values = set(), set()
    before = group() if observe_group else {}
    prep_us = allocated_kib = 0
    start = time.perf_counter_ns()
    with ExitStack() as stack:
        if mode == "branch":
            with Box(image) as source:
                require(guest(source,"printf ready")=="ready","bad seed")
                # Linux initializes boot_id on first read. Force that read
                # before taking the snapshot so this verifies inheritance.
                seed_id = uuid.UUID(guest(source,"cat /proc/sys/kernel/random/boot_id").strip())
                seed = stack.enter_context(source.template())
                allocated_kib = os.fstat(seed._file.fileno()).st_blocks // 2
            prep_us = (time.perf_counter_ns()-start)/1000
        for index in range(count):
            begin = time.perf_counter_ns()
            vm = stack.enter_context(seed.branch() if mode == "branch" else Box(image))
            require(guest(vm,"printf ready")=="ready", "guest did not answer")
            boot_us = (time.perf_counter_ns()-begin)/1000
            guests.append(vm)
            trim_us = shared_kib = 0
            if mode != "branch":
                trim_us, result = timed(vm.trim, share_kernel=mode=="shared-code")
                shared_kib = result.get("shared_kernel_kib",0)
                require(bool(shared_kib)==(mode=="shared-code"),result)
            identity = guest(vm, "cat /proc/sys/kernel/random/boot_id /proc/sys/kernel/random/uuid")
            boot, token = map(uuid.UUID, identity.splitlines())
            ids.add(boot)
            values.add(token)
            vm.write("token",str(token))
            rows.append(dict(index=index, ready_us=boot_us, trim_us=trim_us, shared_kib=shared_kib,
                             ready_and_trim_us=boot_us+trim_us, token=str(token)))
        require(ids == {seed_id} if mode=="branch" else len(ids)==count,
                f"unexpected {len(ids)} boot IDs in {mode}")
        require(len(values)==count, f"received only {len(values)} distinct UUIDs")
        launched = (time.perf_counter_ns() - start) / 1000
        ticks = [cpu(vm) for vm in guests]
        time.sleep(0.35)
        for vm,row,prev in zip(guests,rows,ticks):
            row.update(memory(vm),idle_ticks=cpu(vm)-prev)
        after = group() if observe_group else {}
        for vm,row in zip(guests,rows):
            latency, data = timed(guest,vm,"cat token")
            require(data==row.pop("token"),"guest state changed")
            row["verify_us"] = latency
        group_delta = {k:round((after[k]-v)/count/1024,2) for k,v in before.items()}
        totals = {k:sum(r[k] for r in rows) for k in ("pss_kib","anon_kib","rss_kib","idle_ticks")}
        report.record(image,rows,mode=mode,guests=count,prep_us=prep_us,seed_kib=allocated_kib,
                      startup_including_checks_us=launched, distinct_boot_ids=len(ids),
                      unique_tokens=len(values), whole_group_delta_kib_per_vm=group_delta,
                      group_before=before,group_after=after,totals=totals,
                      average_pss_kib=totals["pss_kib"]/count, idle_ticks=totals["idle_ticks"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=128)
    parser.add_argument("--images", nargs="+", default=["alpine","ubuntu"])
    parser.add_argument("--cgroup", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/density.json")
    args = parser.parse_args()
    require(1 <= args.count <= 1024, "choose a guest count of 1-1024")
    run = Run(args.output, ["kernel-text",*(i+".sqfs" for i in args.images)], __doc__)
    for index, image in enumerate(args.images):
        for mode in ["fresh","shared-code","branch"][::(-1)**index]:
            sample(run,image,mode,args.count,args.cgroup)
    run.finish()


if __name__ == "__main__":
    main()
