#!/usr/bin/env python3
"""Transfer a file from Alpine to Ubuntu via client bytes or a sealed descriptor.

Each measurement has a fresh client process and two KVM guests. Generate
random bytes in the source guest and verify both guest hashes and the exact
byte count. Time from the first download request through the final upload
response. Read client high-water RSS before and after that interval. Peak
growth is a lower bound and excludes kernel file cache and both VMMs.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from measure import Box, ROOT, Run, pss, require


def rss():
    return int(re.search(r"^VmHWM:\s+(\d+)",Path("/proc/self/status").read_text(),re.M)[1])


def transfer(size, mode, transport):
    memory = max(192, (size >> 20)*3+128)
    with (Box("alpine",memory=memory,transport=transport) as src,
          Box("ubuntu",memory=memory,transport=transport) as dst):
        expected = src.checked("exec",cmd=f"head -c {size} /dev/urandom > data && sha256sum data",
                               timeout_ms=60000)["stdout"]
        dst.checked("exec",cmd="test ! -e data")
        before = rss()
        cpu = time.process_time_ns()
        start = time.perf_counter_ns()
        if mode == "sealed":
            with src.open_artifact("data",max_bytes=size) as file:
                mid = time.perf_counter_ns()
                sent = dst.put_artifact("data",file,max_bytes=size)
        else:
            data = src.get("data",max_bytes=size)
            mid = time.perf_counter_ns()
            sent = dst.put("data",data,max_bytes=size)
        end = time.perf_counter_ns()
        used = time.process_time_ns()-cpu
        after = rss()
        require(sent["size_bytes"] == size,sent)
        actual = dst.checked("exec",cmd="sha256sum data",timeout_ms=60000)["stdout"]
        require(expected == actual, "guest file differs")
        return dict(client_version=sys.version.split()[0],digest=actual.split()[0],
                    bytes=sent["size_bytes"],download_us=(mid-start)/1000,upload_us=(end-mid)/1000,
                    client_cpu_us=used/1000,before_kib=before,peak_kib=after,
                    vmm_pss_kib=pss(src)+pss(dst),guest_mib=memory)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rounds",type=int,default=6)
    p.add_argument("--kib",nargs="+",type=int,default=[256,4096,65536])
    p.add_argument("--runtimes",nargs="+",choices=["python","node","bun"],default=["python"])
    p.add_argument("--transport",choices=["pipe","shared"],default="shared")
    p.add_argument("--output",type=Path,default=ROOT/"bench/results/artifacts.json")
    p.add_argument("--worker",choices=["sealed","bytes"],help=argparse.SUPPRESS)
    args = p.parse_args()
    if not (1 <= args.rounds <= 256 and all(1 <= i <= 262144 for i in args.kib) and
            all(len(x) == len(set(x)) for x in (args.kib,args.runtimes))):
        p.error("use distinct sizes of 1–262144 KiB, unique runtimes and 1–256 rounds")
    if args.worker:
        print(json.dumps(transfer(args.kib[0]<<10,args.worker,args.transport)))
        return
    inputs = ["alpine.sqfs","ubuntu.sqfs","../bloodbox.py","../bench/artifacts.py"]
    if any(r != "python" for r in args.runtimes):
        inputs += ["bbtemplates.node","../bench/artifacts.mjs","../bench/js_measure.mjs",
                   "../sdk/bloodbox.mjs","../sdk/templates.mjs","../sdk/artifacts.mjs","../sdk/rpc.mjs",
                   "../sdk/sessions.mjs"]
    report = Run(args.output,inputs,__doc__)
    for kib in args.kib:
        for runtime in args.runtimes:
            trials = {"sealed":[], "bytes":[]}
            for n in range(args.rounds):
                for pos,mode in enumerate(list(trials)[::1 if n%2 else -1]):
                    cmd = ([sys.executable,__file__,"--worker",mode,"--kib",str(kib),
                            "--transport",args.transport] if runtime == "python" else
                           [runtime,"bench/artifacts.mjs",str(kib<<10),mode,args.transport])
                    result = subprocess.run(cmd,cwd=ROOT,stdout=subprocess.PIPE,check=True,timeout=180)
                    row = json.loads(result.stdout)
                    require(row["bytes"] == kib<<10 and re.fullmatch("[0-9a-f]{64}",row["digest"]),row)
                    elapsed = row["download_us"]+row["upload_us"]
                    trials[mode].append(dict(row,round=n,position=pos,total_us=elapsed,
                                             mib_per_s=kib*1e6/(1024*elapsed),
                                             growth_kib=row["peak_kib"]-row["before_kib"]))
            for mode,samples in trials.items():
                report.record("artifacts",samples,client=runtime,mode=mode,kib=kib,transport=args.transport)
    report.finish()


if __name__ == "__main__":
    main()
