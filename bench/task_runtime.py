#!/usr/bin/env python3
"""One isolated block of developer tasks. Run through dev_tasks.py."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
import importlib.metadata
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bench"), str(ROOT)]
from agent_vms import IMAGES, Machine, memory, SMOL
from measure import require
from run import PROCESS_TOOLS, TOOLS, oci_command
from task_workload import task, TOOLS as LANGUAGES

START = time.perf_counter_ns


def since(start):
    return (START() - start) / 1000


def check(output, expected):
    require(output == expected, f"expected {expected!r}, received {output!r}")


def boot(tool, image, ram, label):
    import firecracker_bench as fc
    cls, binary = {
        "qemu": (fc.Qemu, "qemu-system-x86_64"),
        "cloud-hypervisor": (fc.CloudHypervisor, ROOT / ".tools/ch/v55.0"),
        "libkrun": (fc.Libkrun, ROOT / "build/bb-krun"),
    }[tool] if tool != "firecracker" else (fc.VM, fc.firecracker())
    fields = subprocess.check_output([binary, "--version"], text=True).split()
    label.update(version=fields[3] if cls is fc.Qemu else fields[1].lstrip("v"))
    if cls is fc.VM:
        require(label["version"] == fc.VERSION, label)
    return cls(binary, fc.initrd(), ROOT / f"build/{image}.sqfs", ram)


@contextmanager
def process_start(tool, path, label):
    binary = {"bubblewrap": "bwrap", "gvisor": ROOT / ".tools/gvisor/runsc"}.get(tool, tool)
    label["version"] = subprocess.check_output([binary, "--version"], text=True).splitlines()[0].split()[-1]
    loop = 'while IFS= read -r line;do /bin/sh -c "$line" || exit 1; printf "\\n";done'
    if tool == "bubblewrap":
        args = [binary, "--unshare-all", "--die-with-parent", "--new-session",
                "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", path, "/",
                "--tmpfs", "/tmp", "--dev", "/dev", "--proc", "/proc", "--chdir", "/tmp",
                "/bin/sh", "-c", loop]
    else:
        args = oci_command(tool, binary, path, loop)
    begin = START()
    with subprocess.Popen(args, cwd=path.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        def run(command):
            p.stdin.write(command.encode() + b"\n")
            p.stdin.flush()
            if not select.select([p.stdout], [], [], 30)[0]:
                raise TimeoutError("no response from local process runner")
            data = p.stdout.readline()
            require(data.endswith(b"\n"), (tool, data))
            return data.decode()[:-1]
        try:
            yield begin, run
            p.stdin.close()
            require(p.wait(timeout=10) == 0, "process runner failed")
        finally:
            if p.poll() is None:
                p.kill()


@asynccontextmanager
async def machine(args, first, label, resources):
    tool, image, ram = args.runtime, "task-" + args.image, args.memory
    command, expected = first
    if tool.startswith("bloodbox"):
        from bloodbox import Box, __version__
        label["version"] = __version__
        root = image + "-dax" if tool == "bloodbox-dax" else image
        start = START()
        with Box(root, memory=ram) as vm:
            def shell(line):
                r = vm.checked("exec", cmd=line)
                require(not r["stderr"] and not r["stdout_truncated"] and not r["stderr_truncated"], r)
                return r["stdout"]
            check(shell(command), expected)
            yield since(start), shell, lambda: memory(vm.process.pid)
    elif tool in PROCESS_TOOLS:
        with process_start(tool, resources["root"], label) as (start, shell):
            check(shell(command), expected)
            yield since(start), shell, None
    elif tool == "microsandbox":
        import microsandbox_bench as ms
        label["version"] = importlib.metadata.version("microsandbox")
        name = "btask" + uuid.uuid4().hex[:16]
        start = START()
        try:
            sandbox = await ms.Sandbox.create(name, image=resources["ref"], cpus=1, memory=ram,
                network=ms.Network.none(), pull_policy=ms.PullPolicy.NEVER)

            async def shell(line):
                r = await ms.sh(sandbox, line)
                require(r.exit_code == 0 and not r.stderr_bytes, (r.exit_code, r.stderr_bytes))
                return r.stdout_bytes.decode()

            check(await shell(command), expected)
            yield since(start), shell, lambda: (ms.pss_kib(name), 1)
        finally:
            await ms.destroy(name)
    elif tool == "boxlite":
        import boxlite
        label["version"] = importlib.metadata.version("boxlite")
        runtime = resources["runtime"]
        start = START()
        box = await runtime.create(boxlite.BoxOptions(rootfs_path=str(IMAGES / image), memory_mib=ram,
                                    cpus=1, network=resources["net"], auto_delete=False))
        try:
            await box.start()

            async def shell(line):
                out = await box.exec("/bin/sh", ["-c", line], timeout_secs=30, sync=True)
                require(out.exit_code == 0 and not out.error_message and not out.stderr
                        and not out.stdout_truncated and not out.stderr_truncated, out)
                return out.stdout

            async def footprint():
                info = await box.info()
                require(info.cpus == 1 and info.memory_mib == ram and
                        info.network.inbound.mode == info.network.outbound.mode == "disabled", "BoxLite options")
                return memory(info.state.pid)

            check(await shell(command), expected)
            yield since(start), shell, footprint
        finally:
            await runtime.remove(box.id, force=True)
    elif tool == "smolvm":
        label["version"] = subprocess.check_output([SMOL, "--version"], text=True).split()[-1]
        vm = Machine()
        start = START()
        vm.run("create", "--image", IMAGES / (image + ".tar"), "--mem", str(ram), "--cpus", "1")
        try:
            vm.run("start", "--branchable")
            check(vm.shell(command), expected)
            elapsed = since(start)

            def footprint():
                status = json.loads(vm.run("status", "--json"))
                require(status["state"] == "running" and status["cpus"] == 1 and
                        status["memory_mib"] == ram and status["network"] is False, status)
                return memory(status["pid"])

            with vm.stream() as shell:
                yield elapsed, shell, footprint
        finally:
            vm.close()
    else:
        vm = boot(tool, image, ram, label)
        try:
            elapsed = vm.boot(command, expected.encode())
            yield elapsed, vm.execute, lambda: memory(vm.process.pid)
        except Exception:
            if vm.log.exists():
                print(vm.log.read_text(errors="replace")[-2000:], file=sys.stderr)
            raise
        finally:
            vm.close()


async def collect(args, label, assets, index):
    cold = task(args.image, index)
    async with machine(args, cold.steps[0], label, assets) as (elapsed, call, footprint):
        async def run(command):
            answer = call(command)
            if asyncio.iscoroutine(answer):
                answer = await answer
            return answer

        async def checked(steps):
            for command, expected in steps:
                check(await run(command), expected)

        # The first command is always the complete original program. Setup of a
        # persistent warm channel, where applicable, is excluded from warm loops.
        await checked(cold.steps[1:])
        exe, uid, kernel = (await run(cold.probe)).split("|")
        require(re.fullmatch(r"[a-f0-9]{64}", exe) and uid.isdigit() and kernel, (exe, uid, kernel))
        for key, value in (("exe_sha256", exe), ("guest_uid", int(uid)), ("kernel", kernel)):
            require(label.setdefault(key, value) == value, f"{key} changed")
        row = dict(first_task_us=elapsed, warm_task_us=[], warm_loop_us=[])
        if index >= 0:
            for i in range(args.calls):
                actions = task(args.image, (index + 1) * args.calls + i).steps
                begin = START()
                await checked(actions[:1])
                row["warm_task_us"].append(since(begin))
                await checked(actions[1:])
                row["warm_loop_us"].append(since(begin))
            if footprint:
                await asyncio.sleep(.25)
                size = footprint()
                if asyncio.iscoroutine(size):
                    size = await size
                kib, processes = size
                require(kib and kib > 0 and processes > 0, "process memory missing")
                row.update(after_loop_pss_kib=kib, processes=processes)
        start = START()
    row["teardown_us"] = since(start)
    return row


async def block(args, stage):
    tool, image = args.runtime, args.image
    out = dict(tool=tool, image=image, memory_mib=None if tool in PROCESS_TOOLS else args.memory,
               block=args.block, samples=[])
    assets = {}
    if tool in PROCESS_TOOLS:
        root = stage / "root"
        subprocess.run(["unsquashfs", "-no-xattrs", "-processors", "2", "-d", root,
                        ROOT / f"build/task-{image}.sqfs"], check=True, stdout=subprocess.DEVNULL)
        assets["root"] = root
    elif tool == "microsandbox":
        import microsandbox_bench as ms
        binary = ms.msb_path()
        ref = (IMAGES / ("task-" + image + ".ref")).read_text().strip()
        require(re.fullmatch("localhost/bb-task-" + image + r":[a-f0-9]{24}", ref), ref)
        if subprocess.run([binary, "image", "inspect", ref], capture_output=True, timeout=60).returncode:
            subprocess.run([binary, "image", "load", "--input", IMAGES / ("task-" + image + ".tar")],
                           check=True, stdout=sys.stderr, timeout=600)
        subprocess.run([binary, "image", "inspect", ref], check=True, stdout=subprocess.DEVNULL, timeout=60)
        assets["ref"] = ref
    elif tool == "boxlite":
        import boxlite
        assets["net"] = boxlite.NetworkSpec(outbound=boxlite.OutboundNetworkSpec(mode="disabled"),
                                             inbound=boxlite.InboundNetworkSpec(mode="disabled"))
        assets["runtime"] = boxlite.Boxlite(boxlite.Options(home_dir=str(stage)))
    try:
        # Prepare images outside measurement for every runtime, even those
        # without an archive import. Preserve this first sample separately.
        out["preparation"] = await collect(args, out, assets, -1)
        for i in range(args.boots):
            out["samples"].append(await collect(args, out, assets, args.block * args.boots + i))
    finally:
        if "runtime" in assets:
            assets["runtime"].close()
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, choices=[*TOOLS, "bloodbox-dax"])
    parser.add_argument("--image", required=True, choices=LANGUAGES)
    parser.add_argument("--memory", type=int, default=256)
    parser.add_argument("--boots", type=int, default=1)
    parser.add_argument("--calls", type=int, default=2)
    parser.add_argument("--block", type=int, default=0)
    args = parser.parse_args()
    if not os.getuid() or min(args.boots, args.calls) < 1 or args.block < 0:
        parser.error("run unprivileged with positive sample counts and nonnegative block number")
    with tempfile.TemporaryDirectory(prefix="task-", dir=ROOT / ".tools") as tmp:
        if args.runtime in ("smolvm", "boxlite", "microsandbox"):
            path = os.environ["PATH"]
            os.environ.clear()
            os.environ.update(HOME=tmp, PATH=path)
        result = asyncio.run(block(args, Path(tmp)))
    print(json.dumps(result, allow_nan=False))
