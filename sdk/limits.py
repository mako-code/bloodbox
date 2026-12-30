"""Host resource limits for one VM process, in its own systemd user scope."""
import os
import sys


def check(limits):
    """Return a normalized copy. cpus counts host CPUs, memory is MiB for the whole process."""
    if limits is None:
        return None
    if not sys.platform.startswith("linux") or not isinstance(limits, dict) or not limits \
            or set(limits) - {"cpus", "memory"}:
        raise ValueError("limits requires Linux and a dictionary with cpus, memory or both")
    cpus, memory = limits.get("cpus"), limits.get("memory")
    if cpus is not None and (type(cpus) not in (int, float) or not 0.01 <= cpus <= 1024):
        raise ValueError("the cpus limit counts host CPUs, from 0.01 to 1024")
    if memory is not None and (type(memory) is not int or not 32 <= memory <= 1 << 24):
        raise ValueError("the memory limit is a whole number of MiB, at least 32")
    if cpus is None and memory is None:
        raise ValueError("set a cpus or memory limit")
    return {k: v for k, v in (("cpus", cpus), ("memory", memory)) if v is not None}


def wrap(limits, command):
    """systemd-run --scope execs the command, so its process ID and descriptors stay the same."""
    if not limits:
        return command
    options = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    if "cpus" in limits:
        options += ["-p", f"CPUQuota={max(1, round(limits['cpus'] * 100))}%"]
    if "memory" in limits:
        options += ["-p", f"MemoryMax={limits['memory']}M", "-p", "MemorySwapMax=0"]
    return [*options, "--", *command]


def environment(limits):
    """What systemd-run needs to find the user's service manager."""
    names = ("PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if limits else ()
    return {name: os.environ[name] for name in names if name in os.environ}
