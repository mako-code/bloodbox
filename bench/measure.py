"""Common measurements for checked, local KVM trials. All latencies in µs."""
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloodbox import Box


def require(condition, message):
    if not condition:
        raise RuntimeError(str(message))


def now():
    return datetime.now(timezone.utc).isoformat()


def timed(fn, *args, **kwargs):
    started = time.perf_counter_ns()
    result = fn(*args, **kwargs)
    return (time.perf_counter_ns() - started) / 1000, result


def guest(vm, command, **options):
    r = vm.exec(command, **options)
    require(r["ok"] and not r["timed_out"] and not r["stdout_truncated"]
            and not r["stderr_truncated"], (command, r))
    return r["stdout"]


def pss(vm):
    lines = Path(f"/proc/{vm.process.pid}/smaps_rollup").read_text().splitlines()
    return int(next(line.split()[1] for line in lines if line.startswith("Pss:")))


def cpu_clock(pid):
    """Include the Python controller, VMM and all vCPU threads in each sample."""
    getclockid = ctypes.CDLL(None).clock_getcpuclockid
    getclockid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    getclockid.restype = ctypes.c_int
    clock = ctypes.c_int()
    status = getclockid(pid, ctypes.byref(clock))
    if status:
        raise OSError(status, "clock_getcpuclockid")
    return lambda: time.process_time_ns() + time.clock_gettime_ns(clock.value)


def stats(samples):
    values = sorted(samples)
    return dict(count=len(values), median=statistics.median(values),
                p95=values[math.ceil(0.95 * len(values)) - 1], maximum=values[-1])


def digest(artifacts):
    result = {}
    for artifact in sorted(set(artifacts)):
        with (ROOT/"build"/artifact).open("rb") as f:
            result[artifact] = hashlib.file_digest(f, "sha256").hexdigest()
    return result


class Run:
    """Preserve individual samples and never replace good evidence after a failed run."""
    def __init__(self, path, artifacts, description):
        self.target = Path(path)
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.interim = self.target.with_suffix(".partial")
        self.artifacts = ["bloodbox", "libbbchannel.so", "initrd", "vmlinux", *artifacts]
        cpu = next(l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                   if l.startswith("model name"))
        self.data = dict(started_utc=now(), description=description, complete=False, trials=[],
                         cpu=cpu, cpus_allowed=len(os.sched_getaffinity(0)), host=platform.release(),
                         python=platform.python_version(), sha256=digest(self.artifacts))
        self.save()

    def save(self):
        self.interim.write_text(json.dumps(self.data, indent=2, allow_nan=False) + "\n")

    def record(self, name, samples, **options):
        results = {k: stats([s[k] for s in samples]) for k in samples[0]
                   if k.endswith(("_us", "_kib", "_mib", "_iops", "_per_s"))}
        self.data["trials"].append(dict(name=name, options=options, summary=results, samples=samples))
        self.save()
        printable = {k: v for k,v in options.items() if not isinstance(v, dict)}
        print(name, printable, {k:round(s["median"], 1) for k,s in results.items()}, flush=True)

    def finish(self):
        require(digest(self.artifacts) == self.data["sha256"], "artifacts changed during the run")
        self.data.update(complete=True, finished_utc=now())
        self.save()
        self.interim.replace(self.target)
