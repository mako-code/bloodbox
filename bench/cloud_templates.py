#!/usr/bin/env python3
"""Pair sealed and filesystem captures of the same paused cloud guest."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time
from uuid import UUID, uuid4

from cloud import BASE, BOOT, NETWORK, IMAGES, content, ready, reply, user_data
from measure import Run, ROOT, pss, require, timed
from bloodbox import System, Volume


def benchmark(run, distro, cpus, rounds, console):
    print("Paired cloud templates", distro, cpus, flush=True)
    image = IMAGES[distro]
    nonces = set()
    generations = set()
    attempts = {(storage, trained): [] for storage in ("file", "memory") for trained in (True, False)}
    base = BASE | {"root": content("root")}

    def query(vm, operation="read", rows=base, writing=True):
        response = reply(vm, operation)
        require(response["rows"] == rows and response["transaction"] == writing, response)
        require(response["boot"] == boot_id and response["integrity"] == "ok", response)
        nonce = UUID(response["nonce"])
        require(nonce not in nonces, "kernel UUID repeated")
        nonces.add(nonce)

    def verify(seed):
        start = time.perf_counter_ns()
        create, child = timed(seed.branch)
        with child:
            first, _ = timed(query, child)
            total = (time.perf_counter_ns() - start) / 1000
            info = child.info()
            generation = info["generation_id"]
            require(generation not in generations, "generation repeated")
            generations.add(generation)
            require(info["private_disk"], "trial requires private disk mappings")
            require(info["hint_pages"] == seed.trained_pages, info)
            resident = pss(child)
            second, _ = timed(query, child)
            query(child, "fork")
            query(child, "commit", writing=False)
            query(child, "branch", base | {"branch": content("branch")})
            query(child, "rollback", writing=False)
        return dict(create_us=create, first_sql_us=first, first_result_us=total, second_sql_us=second,
                    after_read_kib=resident, hints=info["hint_pages"])

    with ExitStack() as stack:
        root = Volume.import_raw("db-" + uuid4().hex, image.raw)
        stack.callback(root.delete)
        config = Volume.nocloud("os-" + uuid4().hex, user_data=user_data(image, console), hostname="bb-cloud",
                                network_config=NETWORK)
        stack.callback(config.delete)
        with System(root, kernel=image.profile, memory=1024, cpus=cpus, drives=[config],
                    boot_args=BOOT, disk_mode="file", console=console) as source:
            boot_id = ready(source, distro, cpus)
            generations.add(source.info()["generation_id"])
            query(source, "root")
            # No instruction runs in the source between these captures.
            for i in range(rounds):
                for storage in (("memory", "file") if i % 2 == 0 else ("file", "memory")):
                    capture, seed = timed(source.template, storage=storage)
                    with seed:
                        learn, trained = timed(seed.trained, query)
                        with trained:
                            for warm in ((True, False) if i % 2 else (False, True)):
                                result = verify(trained if warm else seed)
                                result.update(pair=i, capture_us=capture, train_us=learn)
                                attempts[storage, warm].append(result)
                                print(i + 1, storage, "trained" if warm else "plain",
                                      round(capture/1000, 1), round(result["first_result_us"]/1000, 1),
                                      "ms", flush=True)
            query(source, "rollback", BASE, False)
            halt = source.wait_halt("poweroff\n", timeout_ms=120000)
            require(halt.reason == "poweroff", halt.reason)
    for (storage, trained), samples in attempts.items():
        run.record("cloud-templates", samples, disk=distro, cpus=cpus, release=image.release,
                   console=console, storage=storage, trained=trained, nonces=len(nonces), generations=len(generations))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", choices=IMAGES, default=list(IMAGES))
    parser.add_argument("--cpus", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--console", choices=("ttyS0", "hvc0"), default="ttyS0")
    parser.add_argument("--output", type=Path, default=ROOT/"bench/results/cloud-templates.json")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 1000 or not 1 <= args.cpus <= 32:
        parser.error("use 1–1000 rounds and 1–32 CPUs")
    files = ["../bench/cloud.py", "../bench/cloud_guest.py", "../bench/cloud_templates.py",
             "../bloodbox.py", "../sdk/serial.py", "../sdk/storage.py", "../sdk/nocloud.py",
             "../sdk/commit.py", "../scripts/cloud_images.py"]
    for distro in args.images:
        image = IMAGES[distro]
        files.extend(str(p.relative_to(ROOT/"build")) for p in
                     (image.raw, image.files/"vmlinuz", image.files/"boot-initrd"))
        if distro == "ubuntu":
            files.append(str((image.files/"vmgenid.ko").relative_to(ROOT/"build")))
    run = Run(args.output, files, __doc__)
    for distro in args.images:
        benchmark(run, distro, args.cpus, args.rounds, args.console)
    run.finish()


if __name__ == "__main__":
    main()
