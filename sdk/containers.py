"""Control Docker inside an explicitly enabled bloodbox VM.

No host sockets, named pipes, daemon discovery or remote connections. Docker
access gives effective root access inside this VM. Keep one trust domain.
"""
import json
import math
import re
import sys
import uuid


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@-]*", value):
        raise ValueError("invalid guest container or image identifier")
    return value


def _argv(command):
    if command is None:
        return []
    if isinstance(command, str):
        return ["/bin/sh", "-c", command]
    if not isinstance(command, (list, tuple)) or not command or not all(isinstance(s, str) for s in command):
        raise ValueError("provide a shell script or an argument list")
    return list(command)


def _environment(values, flag="--env"):
    flags = []
    for key, value in (values or {}).items():
        if not isinstance(value, str) or not isinstance(key, str) or not key or "=" in key:
            raise ValueError("invalid container environment")
        flags.extend([flag, f"{key}={value}"])
    return flags


class Containers:
    """An offline engine in the guest. The CLI always targets its local socket."""

    def __init__(self, box):
        if not box.docker:
            raise RuntimeError("start Box('docker', docker=True) to use the guest engine")
        self.box = box

    def _checked(self, *args, timeout_ms=60000):
        result = self.box.checked("exec", argv=["docker", *args], limit=262144, timeout_ms=timeout_ms)
        if result["stdout_truncated"]:
            raise ValueError("container CLI response truncated")
        return result["stdout"].strip()

    def info(self):
        """Return the engine's own description."""
        return json.loads(self._checked("info", "--format", "{{json .}}"))

    def images(self):
        """List the images in this VM."""
        result = self._checked("image", "ls", "--format", "{{json .}}")
        return [json.loads(row) for row in result.splitlines()]

    def build(self, tag, *, context="", dockerfile="Dockerfile", build_args=None,
              target=None, no_cache=False, timeout_ms=120000, limit=65536):
        """Build from a guest workspace directory with the VM's offline BuildKit."""
        if (not isinstance(dockerfile, str) or not dockerfile
                or any(p in ("", ".", "..") for p in dockerfile.split("/"))):
            raise ValueError("use a Dockerfile path relative to the build context")
        args = ["docker", "build", "--network=none", "--pull=false", "--progress=plain",
                "--file", dockerfile, "--tag", _identifier(tag)]
        if target is not None:
            args.extend(["--target", _identifier(target)])
        if no_cache:
            args.append("--no-cache")
        args.extend(_environment(build_args, "--build-arg"))
        args.append(".")
        return self.box.exec(args, cwd="" if context == "." else context, capture="tail",
                             timeout_ms=timeout_ms, limit=limit)

    def remove_image(self, image):
        """Remove an image."""
        self._checked("image", "rm", _identifier(image))

    def load(self, distribution):
        """Return a guest-local image, importing the packaged rootfs on Linux."""
        if distribution not in ("alpine", "ubuntu"):
            raise ValueError("choose alpine or ubuntu")
        if sys.platform == "darwin":
            # The native profile loads arm64 OCI archives when built.
            # Verify local presence before use, without a remote pull.
            tag = f"{distribution}:latest"
            self._checked("image", "inspect", "--format", "{{.Id}}", tag)
            return tag
        tag = f"bloodbox/{distribution}:local"
        self._checked("import", "--change", "ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                      "--change", 'CMD ["/bin/sh"]', f"/opt/images/{distribution}.tar.gz", tag)
        return tag

    def list(self, *, all=False):
        """List running containers, or all of them."""
        result = self._checked("ps", *(["-a"] if all else []), "--format", "{{json .}}")
        return [json.loads(row) for row in result.splitlines()]

    def get(self, identifier):
        """Return a handle to an existing container."""
        return Container(self, _identifier(identifier))

    def _run_args(self, image, command, *, name=None, cpus=None, memory=None, pids=128,
                  env=None, user=None, read_only=False, workspace=None, data=None):
        options = ["--network=none", "--pull=never", "--cap-drop=ALL",
                   "--security-opt=no-new-privileges"]
        if name is not None:
            options.extend(["--name", _identifier(name)])
        if user is not None:
            options.extend(["--user", str(user)])
        if read_only:
            options.append("--read-only")
        if data is not None and not self.box.volume:
            raise ValueError("a data mount requires a guest volume")
        for path, mode in (("/workspace", workspace), ("/data", data)):
            if mode is None:
                continue
            if mode not in ("ro", "rw"):
                raise ValueError("guest mounts take 'ro' or 'rw'")
            access = ",readonly" if mode == "ro" else ""
            options.extend(["--mount", f"type=bind,source={path},target={path}{access}"])
        if workspace is not None:
            options.extend(["--workdir", "/workspace"])
        for value, flag, unit in ((cpus, "--cpus", ""), (memory, "--memory", "m"),
                                  (pids, "--pids-limit", "")):
            if value is not None:
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"{flag} must be positive")
                options.extend([flag, f"{value}{unit}"])
        return [*options, *_environment(env), _identifier(image), *_argv(command)]

    def _cleanup(self, label):
        # A timed-out CLI can leave a daemon-owned job behind. Restrict
        # cleanup to this invocation's label, even if a name was supplied.
        ids = self._checked("ps", "-aq", "--no-trunc", "--filter", f"label={label}").splitlines()
        for identifier in ids:
            if not re.fullmatch("[0-9a-f]{64}", identifier):
                raise RuntimeError("invalid guest container ID during cleanup")
            self.box.exec(["docker", "rm", "--force", "--volumes", identifier], timeout_ms=30000)
        if self._checked("ps", "-aq", "--filter", f"label={label}"):
            raise RuntimeError("could not clean up the timed-out guest container")

    def run(self, image, command=None, *, stdin=None, timeout_ms=60000, limit=16384,
            capture="head", **options):
        """Run once and return the normal exec result, including nonzero exit codes."""
        args = self._run_args(image, command, **options)
        label = "io.bloodbox.run=" + uuid.uuid4().hex
        result = self.box.exec(["docker", "run", "--rm", "-i", "--label", label, *args],
                               stdin=stdin, timeout_ms=timeout_ms, limit=limit, capture=capture)
        if result.get("timed_out"):
            self._cleanup(label)
        return result

    def run_many(self, image, commands, *, concurrency=4, timeout_ms=60000, limit=16384,
                 first_slot=1, **options):
        """Run offline sibling containers in waves, with ordered results and bounded logs."""
        if "name" in options or not isinstance(commands, (list, tuple)) or len(commands) > 256:
            raise ValueError("provide up to 256 commands and let Docker assign unique names")
        label = "io.bloodbox.run=" + uuid.uuid4().hex
        tasks = [["docker", "run", "--rm", "--label", label,
                  *self._run_args(image, command, **options)] for command in commands]
        with self.box._lock:
            try:
                results = self.box.parallel(tasks, concurrency=concurrency, first_slot=first_slot,
                                            timeout_ms=timeout_ms, limit=limit)
            except BaseException as error:
                try:
                    self._cleanup(label)
                except Exception as cleanup:
                    error.add_note(f"Docker cleanup also failed: {cleanup}")
                raise
            if any(r["timed_out"] for r in results):
                self._cleanup(label)
            return results

    def start(self, image, command=None, **options):
        """Start a detached container. Use the returned handle as a context manager."""
        args = self._run_args(image, command, **options)
        label = "io.bloodbox.run=" + uuid.uuid4().hex
        try:
            identifier = self._checked("run", "-d", "--label", label, *args)
        except RuntimeError:
            self._cleanup(label)
            raise
        if not re.fullmatch("[0-9a-f]{64}", identifier):
            self._cleanup(label)
            raise RuntimeError("no container ID returned")
        return self.get(identifier)


class Container:
    """A container in the guest's engine. A with block removes it at the end."""

    def __init__(self, engine, identifier):
        self.engine = engine
        self.id = identifier
        self._removed = False

    def exec(self, command, *, stdin=None, env=None, timeout_ms=60000, limit=16384,
             capture="head", remove_on_timeout=False):
        """Timeout stops the CLI. Set remove_on_timeout to destroy the container too."""
        result = self.engine.box.exec(["docker", "exec", "-i", *_environment(env),
                                       self.id, *_argv(command)],
                                      stdin=stdin, timeout_ms=timeout_ms, limit=limit, capture=capture)
        if result.get("timed_out") and remove_on_timeout:
            self.remove()
        return result

    def inspect(self):
        """Return the engine's full description of the container."""
        return json.loads(self.engine._checked("inspect", "--type=container", self.id))[0]

    def pause(self):
        """Freeze all processes."""
        self.engine._checked("pause", self.id)

    def resume(self):
        """Continue after pause()."""
        self.engine._checked("unpause", self.id)

    def logs(self, tail=100):
        """Return the last lines of output."""
        return self.engine.box.exec(["docker", "logs", "--tail", str(tail), self.id])

    def stats(self):
        """Return the current resource usage."""
        return json.loads(self.engine._checked("stats", "--no-stream", "--format", "{{json .}}", self.id))

    def restart(self):
        """Stop and start the container."""
        self.engine._checked("restart", "--timeout", "2", self.id)

    def remove(self):
        """Remove the container, also while it runs."""
        self.engine._checked("rm", "--force", self.id)
        self._removed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if not self._removed:
            self.remove()
