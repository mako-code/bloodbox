#!/usr/bin/env python3
"""Background jobs against real VMs: python3 -I tests/test_jobs.py [TEST...]
Tests that take a VM run on Alpine and Ubuntu, with one and with four virtual CPUs, and in the Docker profile when that is installed."""
import array, base64, concurrent.futures as cf, hashlib, json, os, pathlib, signal, socket, subprocess, sys, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
VMS = [(image, cpus) for image in ("alpine", "ubuntu") for cpus in (1, 4)] + ([("docker", 2)] if (TOP / "build/snapshots/docker").exists() else [])
ALL = bytes(range(256))
RUNS = []


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"
def b64(b): return base64.b64encode(b).decode()


class Box:
    def __init__(self, image, *opts, fds=()):
        self.image, env, give = image, dict(os.environ), list(fds)
        self.sock = None
        if "--checkpoints" in opts:
            self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5); env["BLOODBOX_TEMPLATE_CHAN_FD"] = str(end.fileno()); give.append(end.fileno())
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", *(["--docker"] if image == "docker" else []), *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, pass_fds=give)
        if self.sock: end.close()
    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def get(self): return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): self.send(op, **kw); return self.get()
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def no(self, op, why, **kw): r = self(op, **kw); assert not r["ok"] and why in r["error"] and "running" not in r, (op, kw, r); return r
    def sh(self, cmd, code=0, **kw): r = self.ok("exec", cmd=cmd, **kw); eq((r["code"], cmd), (code, cmd)); return r["stdout"]
    def start(self, cmd, slot=1, **kw): r = self.ok("job_start", slot=slot, **({"cmd": cmd} if isinstance(cmd, str) else {"argv": cmd}), **kw); eq((r["slot"], r["running"], r["paused"]), (slot, True, False)); return r["pid"]
    def io(self, op, slot=1, **kw):
        r = self.ok(op, slot=slot, base64=True, **kw); eq(r["slot"], slot)
        for k in ("stdout", "stderr"): r[k] = base64.b64decode(r[k]); eq(len(r[k]), r[k + "_bytes"]); eq(r[k + "_truncated"], r[k + "_total_bytes"] > len(r[k]))
        return r
    def poll(self, slot=1, **kw): return self.io("job_poll", slot, **kw)
    def stop(self, slot=1, **kw): r = self.io("job_stop", slot, **kw); eq((r["running"], r["paused"], r["timed_out"]), (False, False, False)); return r
    def wait(self, slot=1, **kw): r = self.poll(slot, wait_ms=20000, **kw); eq(r["running"], False); return r
    def jobs(self): return self.ok("jobs")["jobs"]
    def users(self): return len(self.sh('for d in /proc/[0-9]*; do if [ -O "$d" ]; then echo; fi; done')) - 1 # zombies included, without the shell that counts
    def threads(self): return int(self.sh("ls /proc/1/task | wc -l"))
    def template(self): n = self.ok("template")["fd_count"]; ctl = self.sock.recvmsg(16, socket.CMSG_SPACE(64))[1]; fds = list(array.array("i", b"".join(c[2] for c in ctl))); eq(len(fds), n); return fds
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); rc = self.p.wait(30); self.p.stdout.close()
        if self.sock: self.sock.close()
        if not a[0]: eq((rest, rc), (b"", 0))


def test(*opts, vms=VMS):
    def add(f):
        def one(image, cpus):
            with Box(image, "--cpus", str(cpus), *opts) as vm: f(vm)
        RUNS.extend((f.__name__, f"{image}/{cpus}", lambda image=image, cpus=cpus: one(image, cpus)) for image, cpus in vms); return f
    return add
def alone(f): RUNS.append((f.__name__, "", f)); return f


@test()
def start_and_result(vm):
    eq(vm.ok("info")["background_jobs"], True); eq(vm.jobs(), []); vm.sh("mkdir d")
    pid = vm.start(["sh", "-c", 'cat; printf "%s-%s" "$PWD" "$A"; printf error >&2; exit 23'], env={"A": "7"}, cwd="d", stdin=b64(b"in\0"), stdin_base64=True); assert pid > 1
    r = vm.wait(); eq((r["code"], r["stdout"], r["stderr"], r["stdout_total_bytes"], "pid" in r), (23, b"in\0/workspace/d-7", b"error", 17, False))
    for _ in range(3): eq(vm.poll(), r) # kept until the slot is freed
    r = vm.poll(limit=3); eq((r["stdout"], r["stderr"], r["stdout_total_bytes"], r["stderr_total_bytes"]), (b"d-7", b"ror", 17, 5))
    eq(vm.jobs(), [{"slot": 1, "running": False, "paused": False, "code": 23, "stdout_bytes": 17, "stderr_bytes": 5}])
    vm.no("job_start", "in use", slot=1, cmd="true"); eq(vm.stop()["stdout"], b"in\0/workspace/d-7"); eq(vm.jobs(), []); vm.no("job_stop", "no job", slot=1); vm.no("job_poll", "no job", slot=1)
    for cmd, code in (("exit 0", 0), ("kill -9 $$", 137), ("kill -15 $$", 143), ("exec false", 1)): vm.start(cmd); eq(vm.wait()["code"], code); eq(vm.stop()["code"], code)
    vm.start("id -u; id -g; grep -E 'CapEff|CapBnd|NoNew' /proc/self/status | tr -s '\\t0' ' 0'; ls /proc/self/fd | wc -l; ulimit -c"); eq(vm.wait()["stdout"].split(), b"1000 1000 CapEff: 0 CapBnd: 0 NoNewPrivs: 1 4 0".split()); vm.stop()
    r = vm("job_poll", slot=1); eq((r["ok"], r["errno"]), (False, 2)); eq(vm.threads(), 1); eq(vm.users(), 0)

@test(vms=[("alpine", 1), ("ubuntu", 4)])
def refusals(vm):
    """Whatever is not understood exactly changes nothing."""
    for slot in (0, 9, -1, 1.5, "1", True): vm.no("job_start", "", slot=slot, cmd="touch bad")
    for kw in ({}, {"cmd": "touch bad", "argv": ["touch", "bad"]}, {"cmd": "touch bad", "timeout_ms": 5}, {"cmd": "touch bad", "process": 4}, {"cmd": "touch bad", "stdin": 5}, {"cmd": "touch bad", "stdin": "%", "stdin_base64": True}, {"cmd": "touch bad", "cwd": "/tmp"},
               {"cmd": "touch bad", "cwd": "absent"}, {"cmd": "touch bad", "env": ["A=1"]}, {"argv": []}, {"argv": "touch"}, {"cmd": "a\0b"}, {"cmd": "touch bad", "base64": 1}, {"argv": ["touch", 5]}): vm.no("job_start", "", slot=1, **kw)
    r = vm("job_start", slot=1, argv=["no-such-program"]); eq((r["ok"], r["code"], r["error"]), (False, 127, "command not found")); r = vm("job_start", slot=1, argv=["/etc/passwd"]); eq((r["ok"], r["code"]), (False, 126))
    eq(vm.jobs(), []); vm.sh("test ! -e bad"); eq(vm.threads(), 1); vm.start("sleep 100", 4)
    for op, kw in (("job_poll", {"wait_ms": 120001}), ("job_poll", {"wait_ms": -1}), ("job_poll", {"limit": 0}), ("job_poll", {"limit": "9"}), ("job_poll", {"timeout_ms": 1}), ("job_stop", {"wait_ms": 1}), ("job_pause", {"timeout_ms": 0}), ("job_resume", {"limit": 1}), ("job_poll", {"slot": 3}), ("job_kill", {}), ("jobs", {"slot": 1})):
        vm.no(op, "", **{**({"slot": 4} if op != "jobs" else {}), **kw})
    for kw in ({}, {"timeout_ms": 0}, {"timeout_ms": 120001}, {"timeout_ms": 5, "slot": 1}, {"timeout_ms": "5"}): vm.no("advance", "", **kw)
    eq([(j["slot"], j["running"]) for j in vm.jobs()], [(4, True)]); eq(vm.stop(4)["code"], 137)

@test()
def rolling_tails(vm):
    """A job never waits for a reader, and the last 64 KiB of each stream are exact at any limit."""
    vm.start("head -c 2100003 /dev/zero; printf abc; head -c 500000 /dev/zero >&2; printf def >&2"); r = vm.wait(limit=262144)
    eq((r["stdout"], r["stderr"], r["stdout_total_bytes"], r["stderr_total_bytes"]), (bytes(65533) + b"abc", bytes(65533) + b"def", 2100006, 500003)); r = vm.stop(limit=2); eq((r["stdout"], r["stderr"]), (b"bc", b"ef"))
    want = b"".join(b"%d\n" % i for i in range(1, 60001)); vm.start("seq 60000; seq 7000 >&2")
    for limit in (1, 2, 63, 4096, 65535, 65536, 1 << 20): r = vm.wait(limit=limit); n = min(limit, 65536); eq((r["stdout"], r["stderr"], r["stdout_total_bytes"]), (want[-n:], want[:33893][-n:], len(want)))
    vm.stop()
    # a running one: each reply is a piece of the whole, up to a total that only grows
    vm.start("i=0; while :; do i=$((i+1)); echo $i; done"); last, line = 0, None
    for limit in [17, 1000, 65536] * 12:
        r = vm.poll(limit=limit); assert r["running"] and r["stdout_total_bytes"] >= last; last = r["stdout_total_bytes"]
        lines = r["stdout"].split(b"\n"); num = [int(x) for x in lines[1:-1]]; eq(num, list(range(num[0], num[0] + len(num))) if num else [])
        if num and r["stdout_truncated"]: n = num[0]; eq(sum(9 * 10**k * (k + 2) for k in range(len(str(n)) - 1)) + (n - 10**(len(str(n)) - 1)) * (len(str(n)) + 1), last - len(r["stdout"]) + len(lines[0]) + 1) # the place of a number tells how much came before
    vm.stop(); vm.start("printf '\\377\\0ok'; printf 'caf\\303\\251' >&2"); vm.wait(); r = vm.ok("job_poll", slot=1); eq((r["stdout"], r["stderr"], r["stdout_bytes"], r["stderr_bytes"]), ("\ufffd\0ok", "caf\u00e9", 4, 5)); vm.stop()

@test()
def nothing_written_is_missing(vm):
    """A reply has everything that was written before its request, also when the job is stopped or ends at that moment."""
    vm.sh("mkfifo f"); vm.start("exec 3<>f; while read x <&3; do printf '%s;' \"$x\"; echo $x >at; done"); want = b""
    for i in range(60): want += b"%d;" % i; vm.sh(f"echo {i} > f; until [ \"$(cat at 2>/dev/null)\" = {i} ]; do :; done"); eq((vm.jobs()[0]["stdout_bytes"], vm.poll()["stdout"]) if i % 2 else (len(want), vm.poll()["stdout"]), (len(want), want))
    eq(vm.stop()["stdout"], want)
    for i in range(40): n = 1000 * i + 1; vm.start(f"head -c {n} /dev/zero | tr '\\0' x; echo e >&2; touch d{i}; sleep 100"); vm.sh(f"until test -e d{i}; do :; done"); r = vm.stop(); eq((r["stdout_total_bytes"], set(r["stdout"]), r["stderr"], r["code"]), (n, {120}, b"e\n", 137))

@test()
def binary_input(vm):
    data = ALL * 4096 * 3; vm.start("sleep 0.1; sha256sum; echo end", stdin=b64(data), stdin_base64=True); eq(vm.wait()["stdout"], hashlib.sha256(data).hexdigest().encode() + b"  -\nend\n"); vm.stop()
    vm.start(["cat"], stdin=b64(ALL * 256), stdin_base64=True); eq(vm.wait(limit=65536)["stdout"], ALL * 256); vm.stop(); vm.start("cat; echo $?"); eq(vm.wait()["stdout"], b"0\n"); vm.stop() # no input: at its end at once
    vm.start("cat /dev/stdin /proc/self/fd/0; echo x > /dev/stdout; echo y > /dev/stderr; echo z >&0", stdin="text\u00e9"); r = vm.wait(); eq(r["stdout"], "text\u00e9text\u00e9x\n".encode()); assert r["stderr"].startswith(b"y\n") and r["code"], r; vm.stop() # and only for reading

@test()
def slots_with_processes(vm):
    """Eight slots for both. Each kind is found only under its own name."""
    vm.ok("process_start", process=5, cmd="cat", slot=3); vm.no("job_start", "in use", slot=3, cmd="true"); vm.no("job_poll", "no job", slot=3); vm.no("job_stop", "no job", slot=3)
    for i in (1, 2, 4, 5, 6, 7, 8): vm.start(f"echo {i}; sleep 100", i)
    vm.no("process_start", "all 8", process=6, cmd="cat"); vm.no("process_start", "in use", process=6, slot=8, cmd="cat"); eq([p["slot"] for p in vm.ok("processes")["processes"]], [3]); eq([j["slot"] for j in vm.jobs()], [1, 2, 4, 5, 6, 7, 8]); eq(vm.threads(), 8)
    eq(vm.ok("process_io", process=5, stdin="x", wait_ms=2000)["stdout"], "x"); vm.stop(8); r = vm.ok("process_start", process=6, cmd="cat"); eq(r["slot"], 8); vm.ok("process_close", process=5); vm.start("true", 3); vm.wait(3)
    for i in range(1, 8): eq(vm.stop(i)["stdout"], b"" if i == 3 else b"%d\n" % i)
    vm.ok("process_close", process=6); eq((vm.jobs(), vm.threads(), vm.users()), ([], 1, 0))

@test()
def whole_trees(vm):
    """The end of the program is the end of the job, and takes everything with it that it has started, however that hides. Other jobs and commands are not touched."""
    vm.start("sleep 1000", 2); vm.sh("until pidof sleep; do :; done"); base = vm.users(); hide = "(setsid sleep 1000 &) ; (setsid sh -c 'trap \"\" TERM HUP; while :; do sleep 0.01; echo x; done' &) ; nohup sleep 1000 >/dev/null 2>&1 & "
    vm.start(hide + "sleep 0.05; exit 5"); r = vm.wait(); eq(r["code"], 5); eq(vm.users(), base); n = vm.poll()["stdout_total_bytes"]; time.sleep(0.05); eq(vm.poll()["stdout_total_bytes"], n); vm.stop()
    vm.start(hide + "wait; sleep 1000"); vm.sh("sleep 0.1"); assert any(vm.users() > base + 4 for _ in range(50)); t = time.monotonic(); eq(vm.stop()["code"], 137); assert time.monotonic() - t < 2; eq(vm.users(), base)
    vm.start("for i in $(seq 60); do sleep 1000 & done; sleep 1000", 3); vm.sh("until [ $(pidof sleep | wc -w) -ge 62 ]; do sleep 0.01; done"); vm.stop(3); eq(vm.users(), base)
    r = vm.ok("exec", cmd="(setsid sleep 1000 &); sleep 1000", timeout_ms=200); eq((r["code"], r["timed_out"]), (124, True)); eq(vm.users(), base); eq(vm.jobs()[0]["running"], True) # a command that is ended does not end jobs
    vm.sh("kill -9 $(pidof sleep)"); eq(vm.wait(2)["code"], 137); vm.stop(2); eq((vm.users(), vm.threads()), (0, 1))

@test()
def pipe_end_given_away(vm):
    """Somebody else who still has the pipe of a job open cannot hold up its end."""
    vm.ok("process_start", process=1, cmd="mkfifo k; exec 9<>k; sleep 1000"); vm.start("echo before; echo $$ >pid; sleep 1000"); vm.sh("until test -s pid; do sleep 0.01; done")
    vm.ok("process_start", process=2, cmd="exec 8>/proc/$(cat pid)/fd/1; touch has; while :; do echo other >&8; done"); vm.sh("until test -e has; do sleep 0.01; done")
    t = time.monotonic(); r = vm.stop(); assert time.monotonic() - t < 1 and r["stdout_total_bytes"] > 7, r; eq(vm.threads(), 1); vm.start("echo next"); eq(vm.wait()["stdout"], b"next\n")

@test()
def pause_and_resume(vm):
    vm.start("(while :; do echo c >>c; sleep 0.001; done) & i=0; while :; do i=$((i+1)); echo $i; done", 5); vm.sh("until test -s c; do sleep 0.01; done")
    for _ in range(5):
        r = vm.ok("job_pause", slot=5); eq((r["running"], r["paused"]), (True, True)); a = vm.poll(5, limit=50); size = vm.sh("wc -c <c"); vm.ok("advance", timeout_ms=30); t = time.monotonic(); eq(vm.poll(5, limit=50, wait_ms=5000), a); assert time.monotonic() - t < 1 # it cannot end while it stands still
        eq(vm.sh("wc -c <c"), size); eq(vm.jobs()[0]["paused"], True); vm.ok("job_pause", slot=5); r = vm.ok("job_resume", slot=5); eq(r["paused"], False); vm.ok("job_resume", slot=5); vm.ok("advance", timeout_ms=30); assert vm.poll(5)["stdout_total_bytes"] > a["stdout_total_bytes"]
    vm.ok("job_pause", slot=5); eq(vm.stop(5)["code"], 137); eq(vm.users(), 0); vm.start("true", 5); vm.wait(5); vm.no("job_pause", "has ended", slot=5); vm.no("job_resume", "has ended", slot=5); vm.stop(5)
    vm.start(["sleep", "1000"], 5); vm.ok("job_pause", slot=5); vm.sh("kill -9 $(pidof sleep)"); r = vm.wait(5); eq((r["code"], r["paused"]), (137, False)); vm.stop(5) # somebody else ended it

@test()
def waiting(vm):
    vm.start("sleep 0.3; echo done; exit 4"); t = time.monotonic(); r = vm.poll(wait_ms=50); assert r["running"] and .045 < time.monotonic() - t < .28; r = vm.wait(); assert .25 < time.monotonic() - t < 1.5; eq((r["code"], r["stdout"]), (4, b"done\n")); t = time.monotonic(); vm.wait(); assert time.monotonic() - t < .2; vm.stop()
    vm.start("sleep 0.2; echo first", 1); vm.start("sleep 1000", 2); t = time.monotonic(); r = vm.poll(2, wait_ms=400); assert r["running"] and time.monotonic() - t > .39; eq(vm.jobs()[0]["running"], False); eq(vm.stop(1)["stdout"], b"first\n"); vm.stop(2) # the end of another one is no reason to return
    for ms in (1, 40, 250): t = time.monotonic(); eq(vm.ok("advance", timeout_ms=ms), {"ok": True}); d = time.monotonic() - t; assert ms / 1000 * .95 <= d < ms / 1000 + .2, (ms, d)

@test("--checkpoints")
def going_back(vm):
    """Savepoints, marks, trials and groups put jobs back with their logs, their state and their slots."""
    count = "i=0; while :; do i=$((i+1)); echo $i; test ! -e end$i || exit 9; sleep 0.002; done"; vm.start(count, 5); vm.start("echo over; exit 3", 6); vm.wait(6); vm.ok("job_pause", slot=5); at = vm.poll(5); before = vm.jobs()
    t = vm.ok("savepoint")["ticket"]; vm.ok("job_resume", slot=5); vm.ok("advance", timeout_ms=40); vm.stop(6); vm.start("echo new; sleep 1000", 6); vm.start("sleep 1000", 1); assert vm.poll(5)["stdout_total_bytes"] > at["stdout_total_bytes"]; u = vm.ok("savepoint")["ticket"]; vm.stop(5); eq(len(vm.jobs()), 2); vm.ok("rollback", ticket=u); eq([j["slot"] for j in vm.jobs()], [1, 5, 6]); vm.ok("rollback", ticket=t)
    eq(vm.jobs(), before); eq(vm.poll(5), at); eq(vm.poll(6)["stdout"], b"over\n"); eq(vm.threads(), 2); vm.ok("job_resume", slot=5); vm.ok("advance", timeout_ms=30); a = vm.poll(5)["stdout"]; eq(a, b"".join(b"%d\n" % i for i in range(1, a.count(b"\n") + 1))); assert a.startswith(at["stdout"]) and len(a) > len(at["stdout"])
    vm.ok("mark"); vm.stop(5); vm.ok("rewind"); assert vm.poll(5)["running"]; vm.ok("unmark"); vm.ok("job_pause", slot=5); at = vm.poll(5)
    r = vm.ok("trial", language="exec", cmd="kill -9 -1"); eq(vm.poll(5), at); vm("exec_many", commands=[{"cmd": "kill -9 -1; true"}, {"cmd": "exit 1"}]); eq(vm.poll(5), at); eq(vm.stop(5)["code"], 137); vm.stop(6); eq((vm.users(), vm.threads()), (0, 1))

@test("--checkpoints")
def branches(vm):
    """A template and a snapshot contain running jobs. Every branch goes on with its own, from the same byte."""
    name = f"jb{os.getpid()}-{id(vm)}"; vm.start("i=0; while :; do i=$((i+1)); echo $i; test ! -e go || { cat go; exit 7; }; sleep 0.002; done", 3); vm.start("yes", 4); vm.sh("sleep 0.05"); vm.ok("job_pause", slot=3); at = vm.poll(3); fds = vm.template(); vm.ok("snapshot", name=name); vm.stop(3)
    def branch(i):
        with Box(vm.image, "--checkpoints", *([] if i % 2 else ["--from", name]), fds=fds if i % 2 else ()) as kid:
            eq(kid.poll(3), at); assert kid.poll(4)["running"]; kid.sh(f"echo kid{i} >go"); kid.ok("job_resume", slot=3); r = kid.wait(3); eq(r["code"], 7); assert r["stdout"].startswith(at["stdout"]) and r["stdout"].endswith(b"\nkid%d\n" % i), r["stdout"][-50:]
            a = kid.poll(4)["stdout_total_bytes"]; kid.ok("advance", timeout_ms=20); assert kid.poll(4)["stdout_total_bytes"] > a; eq(kid.stop(4)["code"], 137); eq(kid.stop(3)["code"], 7); kid.ok("rewind"); eq(kid.poll(3), at)
    with cf.ThreadPoolExecutor(3) as ex: list(ex.map(branch, range(6)))
    eq([j["slot"] for j in vm.jobs()], [4]); vm.sh("test ! -e go"); vm.ok("restore", name=name); eq(vm.poll(3), at); vm.stop(3); vm.stop(4); vm.ok("delete", name=name); [os.close(f) for f in fds]

@test("--checkpoints", vms=[v for v in VMS if v[0] != "docker"])
def next_to_everything_else(vm):
    """Jobs go on writing while the agent waits in a command, a cell, a terminal or a connection."""
    vm.start("yes", 1); vm.start("yes >&2", 2); total = lambda: [vm.poll(1)["stdout_total_bytes"], vm.poll(2)["stderr_total_bytes"]]
    def during(f): a = total(); f(); b = total(); assert all(y - x > 1 << 17 for x, y in zip(a, b)), (a, b) # more than pipe and ring hold
    during(lambda: vm.sh("sleep 0.4")); during(lambda: vm.ok("shell", source="x=5; sleep 0.4")); during(lambda: vm.ok("exec_many", commands=[{"cmd": "sleep 0.2"}] * 2)); during(lambda: vm.ok("advance", timeout_ms=400)); during(lambda: vm("wait_port", port=9, timeout_ms=400))
    vm.ok("process_start", process=1, cmd="cat"); during(lambda: vm.ok("process_io", process=1, wait_ms=400)); eq(vm.ok("shell", source="echo $x")["stdout"], "5\n"); during(lambda: time.sleep(0.4))
    a = total(); vm.ok("term_open", cmd="sleep 0.4", wait_ms=2000); r = vm("jobs"); eq(r["ok"], False) if vm.ok("info")["state"] == "terminal" else None
    while vm.ok("info")["state"] == "terminal": vm.ok("term_io", wait_ms=200)
    assert all(y - x > 1 << 17 for x, y in zip(a, total())); vm.stop(1); vm.stop(2); vm.ok("cell_close"); vm.ok("process_close", process=1); eq((vm.users(), vm.threads()), (0, 1))

@test()
def commands_and_files_are_exact(vm):
    """A flood from jobs costs time, but neither changes nor delays the end of what a command reports."""
    for i in range(1, 5): vm.start("yes", i)
    for i in range(30): eq(vm.sh(f"seq {i * 100}"), "".join(f"{k}\n" for k in range(1, i * 100 + 1))); vm.ok("write", path="w", content=str(i)); eq(vm.ok("read", path="w")["content"], str(i))
    for i in range(1, 5): r = vm.stop(i, limit=9); eq(set(r["stdout"]), {10, 121})

@alone
def interrupted_client():
    """A client that goes away in the middle of a wait, by the end of its input or by being killed, leaves nothing."""
    for how in ("close", "kill"):
        vm = Box("alpine"); vm.start("sleep 1000 & yes"); vm.send("job_poll", slot=1, wait_ms=1500 if how == "close" else 60000); t = time.monotonic()
        if how == "close": vm.p.stdin.close(); r = vm.get(); assert r["running"]; eq(vm.p.wait(10), 0)
        else: time.sleep(0.1); vm.p.send_signal(signal.SIGKILL); vm.p.wait(5); vm.p.stdin.close()
        assert time.monotonic() - t < 4; vm.p.stdout.close()

@alone
def persistent_disk():
    """The orderly end of a VM with a disk that is kept does not wait for jobs."""
    disk = TOP / f"build/tmp/jobs-{os.getpid()}.img"
    try:
        with Box("alpine", "--disk", str(disk)) as vm: vm.start("trap '' TERM; while :; do echo x >>log; done"); vm.start("yes", 2); vm.sh("until test -s log; do sleep 0.01; done"); t = time.monotonic()
        assert time.monotonic() - t < 8
        with Box("alpine", "--disk", str(disk)) as vm: eq(vm.jobs(), []); vm.sh("test -s log; ! grep -qv '^x$' log")
    finally: disk.unlink(missing_ok=True)

@test("--checkpoints", vms=[v for v in VMS if v[0] == "docker"])
def containers(vm):
    """A job is a client of the engine like any command: its end is not that of a container without --rm and a terminal or input."""
    vm.start("docker run --rm -i alpine sh -c 'cat; echo err >&2; exit 6'", 1, stdin=b64(b"a\0b"), stdin_base64=True); r = vm.wait(1); eq((r["code"], r["stdout"], r["stderr"]), (6, b"a\0b", b"err\n")); vm.stop(1)
    for i in range(1, 6): vm.start(f"docker run --rm alpine echo {i}", i)
    for i in range(1, 6): eq((vm.wait(i)["stdout"], vm.stop(i)["code"]), (b"%d\n" % i, 0))
    vm.start("docker run --name keep alpine sh -c 'i=0; while :; do i=$((i+1)); echo $i; sleep 0.01; done'", 2); vm.sh("until docker logs keep 2>/dev/null | grep -q 5; do sleep 0.02; done"); t = vm.ok("savepoint")["ticket"]; eq(vm.stop(2)["code"], 137); eq(vm.sh("docker ps --format '{{.Names}}'"), "keep\n"); vm.sh("docker rm -f keep"); vm.ok("rollback", ticket=t)
    a = vm.poll(2)["stdout_total_bytes"]; vm.ok("advance", timeout_ms=300); assert vm.poll(2)["stdout_total_bytes"] > a; vm.sh("docker rm -f keep"); eq(vm.wait(2)["code"], 137); vm.stop(2); eq(vm.ok("info")["guest_docker_engine"], "running"); eq(vm.sh("docker ps -aq"), "")


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1800:], time.time() - t
    with cf.ThreadPoolExecutor(5) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests on {', '.join(dict.fromkeys(v[0] for v in VMS))}, {bad} failed"); sys.exit(bool(bad))


main()
