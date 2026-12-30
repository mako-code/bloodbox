#!/usr/bin/env python3
"""Check nested VM state against a host reference across random edits and forks.

A guest Python process owns a page array, a revision counter and a workspace
file. Every update changes a run of whole pages. Compare both ends of all
pages after every action and the complete contents periodically. Force the
depth boundary, stale tickets and a final return to the outer public mark.
"""
import argparse
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
import random
import time
import zlib

from measure import Box, ROOT, Run, pss, require


def cell(vm, source):
    r = vm.python(source,timeout_ms=30000)
    require(r["ok"] and r["running"] and not r["stderr"], r)
    return r["stdout"].strip()


def exercise(vm, args, seed):
    rng = random.Random(seed)
    depth = args.levels
    pages = args.mib * 256
    shadow = bytearray(pages)
    revision = 0
    stack, retired = [], []
    counts = Counter()
    seen = set()
    fd_path = Path(f"/proc/{vm.process.pid}/fd")
    before = len(list(fd_path.iterdir()))
    peak = pss(vm)
    started = time.monotonic_ns()

    def compare(target, entire=False):
        nonlocal peak
        check = "print(revision,open('revision').read(),zlib.crc32(buf[::4096]),zlib.crc32(buf[4095::4096]))"
        crc = zlib.crc32(shadow)
        result = cell(target, check)
        require(result == f"{revision} {revision} {crc} {crc}", (seed,counts,result,revision,crc))
        counts["validated"] += 1
        if entire:
            crc = 0
            for value in shadow:
                crc = zlib.crc32(bytes([value])*4096, crc)
            require(cell(target, "print(zlib.crc32(buf))") == str(crc), ("heap",revision,counts))
            peak = max(peak,pss(target))
            counts["heap_checks"] += 1

    def change():
        nonlocal revision
        a = rng.randrange(pages)
        n = min(pages-a, rng.choice([1,1,1,4,16,64,256,pages]))
        value = rng.randrange(1,256)
        revision += 1
        shadow[a:a+n] = bytes([value])*n
        cell(vm, f"buf[{a*4096}:{(a+n)*4096}]=bytes([{value}])*{n*4096}\n"
                 "revision += 1\nwith open('revision','w') as f: f.write(str(revision))")
        counts["edits"] += 1
        counts["pages_written"] += n

    def push():
        ticket = vm.create_savepoint()
        require(ticket not in seen, ticket)
        seen.add(ticket)
        stack.append((ticket,revision,shadow[:]))
        counts["pushes"] += 1

    def pop(commit):
        nonlocal revision, shadow
        ticket, old, image = stack.pop()
        if commit:
            reply = vm.release(ticket)
            counts["releases"] += 1
        else:
            reply = vm.rollback(ticket)
            revision, shadow = old, image
            counts["rollbacks"] += 1
        require(reply["ticket"] == ticket and reply["savepoint_depth"] == len(stack),reply)
        retired.append(ticket)

    vm.mark()
    for _ in range(depth):
        push()
        change()
        compare(vm)
    if depth == 16:
        require(not vm.call("savepoint")["ok"], "accepted a 17th level")
    for i in range(args.operations):
        choice = rng.randrange(100)
        if choice < 26 and len(stack)<depth:
            push()
        elif choice < 45 and stack:
            pop(bool(rng.getrandbits(1)))
        elif choice < 52 and (len(stack)>1 or retired):
            ticket = rng.choice(stack[:-1])[0] if len(stack)>1 else rng.choice(retired)
            r = vm.call(rng.choice(["release","rollback"]),ticket=ticket)
            require(not r["ok"],("wrong ticket",ticket,r))
            counts["invalid_order"] += 1
        elif choice < 62:
            r = vm.trial("buf[0]=255; revision=-1; open('revision','w').write('trial')",
                         language="python")
            require(r["ok"] and r.get("rewind_us", -1) >= 0 and not r["stderr"],r)
            counts["trials"] += 1
        elif choice < 65:
            with vm.fork() as child:
                require(child.info()["savepoint_depth"] == 0,"child inherited parent tickets")
                compare(child)
                cell(child, "buf[0]=255; revision=-2; open('revision','w').write('branch')")
            counts["branches"] += 1
        else:
            change()
        require(vm.info()["savepoint_depth"] == len(stack),("depth",i))
        compare(vm, i%25==0)
    while stack:
        pop(False)
        compare(vm)
    vm.rewind()
    vm.unmark()
    revision = 0
    shadow = bytearray(pages)
    compare(vm,True)
    require(before == len(list(fd_path.iterdir())), "descriptor count changed")
    return dict(counts, elapsed_us=(time.monotonic_ns()-started)/1000,
                max_observed_pss_kib=peak, seed=seed, descriptors=before)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operations",type=int,default=300)
    parser.add_argument("--mib",type=int,default=8)
    parser.add_argument("--levels",type=int,default=16)
    parser.add_argument("--cpus",type=int,nargs="+",default=[1,4])
    parser.add_argument("--seed",type=int,default=391003)
    parser.add_argument("--stock",action="store_true")
    parser.add_argument("--origins", nargs="+", default=["fresh","template"],
                        choices=["fresh","template","seedable","sealed-source","sealed-branch"])
    parser.add_argument("--output",type=Path,default=ROOT/"bench/results/savepoint-stress.json")
    args = parser.parse_args()
    if not (1 <= args.operations <= 100000 and 1 <= args.mib <= 64 and 1 <= args.levels <= 16
            and all(1 <= i <= 32 for i in args.cpus) and len(set(args.cpus)) == len(args.cpus)):
        parser.error("use 1–100000 operations, 1–64 MiB, 1–16 levels and distinct counts of 1–32 CPUs")
    files = ["vmlinux","initrd","python-ready.sqfs","libbbchannel.so"]
    if max(args.cpus)>1:
        files += ["vmlinux-smp"]
    if args.stock:
        files += ["kernels/ubuntu/vmlinuz","kernels/ubuntu/initrd"]
    run = Run(args.output,files+["../bench/savepoint_stress.py","../bloodbox.py"],__doc__)
    for kernel in ([None,"ubuntu"] if args.stock else [None]):
        for n in args.cpus:
            for origin in args.origins:
                seeded = origin in ("seedable","sealed-source","sealed-branch")
                for sparse in ((None,) if seeded else (True,False)):
                    with ExitStack() as context:
                        source = context.enter_context(Box("python-ready",cpus=n,kernel=kernel,
                                                     memory=512 if kernel else 256,sparse_ram=sparse,
                                                     seedable=seeded,ram_readahead=seeded))
                        source.write("revision","0")
                        cell(source, f"import zlib; revision=0; buf=bytearray({args.mib}<<20)")
                        if origin.startswith("sealed-"):
                            template = context.enter_context(source.seal_template())
                        if origin in ("template", "sealed-branch"):
                            if origin == "template":
                                template = context.enter_context(source.template())
                            source.close()
                            vm = context.enter_context(template.branch())
                        else:
                            vm = source
                        result = exercise(vm,args,args.seed + len(run.data["trials"]))
                        run.record("stack",[result],origin=origin,sparse=sparse,kernel=kernel or "fast",
                                   cpus=n,levels=args.levels,operations=args.operations,heap_mib=args.mib)
    run.finish()


if __name__ == "__main__":
    main()
