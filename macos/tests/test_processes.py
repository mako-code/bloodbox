#!/usr/bin/env python3
"""Live processes against real VMs: python3 -I tests/test_processes.py [TEST...]
Tests that take a VM run on Alpine and Ubuntu, with one and with four virtual CPUs."""
import base64, concurrent.futures as cf, hashlib, itertools, json, os, pathlib, subprocess, sys, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
VMS = [(image, cpus) for image in ("alpine", "ubuntu") for cpus in (1, 4)]
ALL = bytes(range(256))
RUNS, ids = [], itertools.count(1)
STOP = "until test -e %s; do sleep 0.01; done"


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    def __init__(self, image, *opts):
        self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __call__(self, op, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def ok(self, op, **kw):
        r = self(op, **kw); assert r["ok"], (op, kw, r); return r

    def sh(self, cmd, code=0, **kw):
        r = self.ok("exec", cmd=cmd, **kw); eq((r["code"], cmd), (code, cmd)); return r["stdout"]

    def users(self):
        """Processes of the unprivileged user, zombies included, without the shell that counts them."""
        return len(self.sh('for d in /proc/[0-9]*; do if [ -O "$d" ]; then echo; fi; done')) - 1

    def start(self, cmd, **kw):
        p = Proc(self, next(ids)); p.last = self.ok("process_start", process=p.id, **({"cmd": cmd} if isinstance(cmd, str) else {"argv": cmd}), **kw); return p

    def __enter__(self): return self
    def __exit__(self, *a): self.p.stdin.close(); self.p.wait(20); self.p.stdout.close()


class Proc:
    def __init__(self, vm, id): self.vm, self.id = vm, id

    def io(self, data=b"", **kw):
        r = self.vm.ok("process_io", process=self.id, base64=True, stdin=base64.b64encode(data).decode(), stdin_base64=True, **kw)
        for k in ("stdout", "stderr"):
            r[k] = base64.b64decode(r[k]); eq(len(r[k]), r[k + "_bytes"])
        return r

    def signal(self, action, **kw): return self.vm.ok("process_signal", process=self.id, action=action, **kw)
    def close(self): self.vm.ok("process_close", process=self.id)
    def info(self): return next(p for p in self.vm.ok("processes")["processes"] if p["process"] == self.id)

    def rest(self, data=b"", seconds=20):
        """Everything up to the end of the process and of both streams, after sending data and closing stdin."""
        out, err, end = b"", b"", time.monotonic() + seconds
        while time.monotonic() < end:
            r = self.io(data[:262144], shutdown=len(data) <= 262144, wait_ms=20 if data else 1000, limit=262144)
            data = data[r["input_bytes"]:]; out += r["stdout"]; err += r["stderr"]
            if not r["running"] and r["stdout_eof"] and r["stderr_eof"]: return out, err, r["code"]
        raise AssertionError(f"still running after {seconds} s: {self.info()}")

    def exactly(self, n, seconds=20):
        out, end = b"", time.monotonic() + seconds
        while len(out) < n and time.monotonic() < end: out += self.io(wait_ms=1000, limit=min(262144, n - len(out)))["stdout"]
        eq(len(out), n); return out


def test(*opts, vms=VMS):
    def add(f):
        def one(image, cpus):
            with Box(image, "--cpus", str(cpus), *opts) as vm: f(vm)
        RUNS.extend((f.__name__, f"{image}/{cpus}", lambda image=image, cpus=cpus: one(image, cpus)) for image, cpus in vms)
        return f
    return add


def alone(f): RUNS.append((f.__name__, "", f)); return f


@test()
def pipes_are_binary_and_separate(vm):
    vm.sh("mkdir src")
    p = vm.start('printf "%s" "$PROJECT:$PWD"; printf XYZ >&2; cat; exit 29', env={"PROJECT": "λ"}, cwd="src")
    eq((p.last["slot"], p.last["running"], p.last["stdin_closed"], p.last["stdout_bytes"]), (8, True, False, 0))
    out, err, code = p.rest(ALL + b"\0\n\xff")
    eq((out, err, code), ("λ:/workspace/src".encode() + ALL + b"\0\n\xff", b"XYZ", 29))
    eq(p.info(), dict(process=p.id, slot=8, code=29, running=False, paused=False, stdin_closed=True, stdout_eof=True, stderr_eof=True, stdin_bytes=259, stdout_bytes=len(out), stderr_bytes=3))
    r = p.io(); eq((r["code"], r["stdout"], r["running"]), (29, b"", False)) # asking again changes nothing
    # A process that closes its stdin early keeps running, and the rest of the input is not taken.
    p = vm.start("exec 0<&-; sleep 0.05; printf closed; sleep 0.2; exit 13") # which alone does not end a wait for output
    eq(p.io(wait_ms=5000)["stdout"], b"closed")
    r = p.io(b"x" * 1000, wait_ms=100); eq((r["input_bytes"], r["stdin_closed"], r["running"]), (0, True, True))
    eq(p.rest(), (b"", b"", 13))


@test()
def small_and_partial_reads(vm):
    p = vm.start("printf abcdef; printf 123 >&2; touch ready; cat"); vm.sh(STOP % "ready")
    r = p.io(limit=2); eq((r["stdout"], r["stderr"]), (b"ab", b"12"))
    r = p.io(max_bytes=0); eq((r["output_pending"], r["stdout"], r["stderr"]), (True, b"", b""))
    r = p.io(max_bytes=2); eq((r["stdout"], r["stderr"]), (b"c", b"3")) # shared, so that neither stream waits for the other
    vm.sh("true"); vm.sh("exit 3", 3)
    eq(p.io(limit=1)["stdout"], b"d"); eq(p.io()["stdout"], b"ef")
    r = p.io(max_bytes=0, wait_ms=50); assert "output_pending" not in r and r["running"], r
    p.rest()
    p = vm.start("printf 'first\\r\\nsecond\\n\\nlast'; touch lines; cat"); vm.sh(STOP % "lines")
    for want in (b"first\r\n", b"second\n", b"\n", b"last"): eq(p.io(readline=True)["stdout"], want)
    r = p.io(b"x" * 5000 + b"\ntail\n", readline=True, wait_ms=5000); out = r["stdout"]; assert 1 <= len(out) <= 4096
    while not out.endswith(b"\n"):
        r = p.io(readline=True, wait_ms=5000); assert 1 <= len(r["stdout"]) <= 4096; out += r["stdout"]
    eq(out, b"x" * 5000 + b"\n"); eq(p.io(readline=True, wait_ms=5000)["stdout"], b"tail\n")
    p = vm.start("i=0; while [ $i -lt 300 ]; do printf x; i=$((i+1)); done; echo; echo end; touch many"); vm.sh(STOP % "many") # one byte per write
    line = b""
    while not line.endswith(b"\n"): line += p.io(readline=True)["stdout"]
    eq(line, b"x" * 300 + b"\n"); eq(p.io(readline=True)["stdout"], b"end\n")


@test()
def waiting(vm):
    p = vm.start("read x; sleep 0.3; echo $x; read y")
    t = time.monotonic(); r = p.io(wait_ms=0); assert time.monotonic() - t < .1 and r["stdout"] == b""
    t = time.monotonic(); r = p.io(wait_ms=200); assert .19 < time.monotonic() - t < .3 and r["running"], time.monotonic() - t
    t = time.monotonic(); r = p.io(b"go\n", wait_ms=10000); eq((r["stdout"], r["input_bytes"]), (b"go\n", 3)); assert .28 < time.monotonic() - t < .6
    t = time.monotonic(); r = p.io(b"\n", wait_ms=10000); eq(r["input_bytes"], 1); assert time.monotonic() - t < .3 # the end counts as news too
    eq(p.rest()[2], 0)


@test()
def backpressure(vm):
    quiet = vm.start("sleep 60")
    r = quiet.io(b"q" * 262144, wait_ms=100, shutdown=True); took = r["input_bytes"]
    assert 4096 <= took < 262144 and not r["stdin_closed"], r
    eq(quiet.io(b"q" * 262144, wait_ms=50)["input_bytes"], 0)
    loud = vm.start("i=0; while [ $i -lt 40000 ]; do echo $i; i=$((i+1)); done; touch written") # 228,890 bytes for a pipe of 64 KiB
    time.sleep(.3); vm.sh("test ! -e written")
    out, err, code = loud.rest(); eq((out, err, code), (b"".join(b"%d\n" % i for i in range(40000)), b"", 0)); vm.sh("test -e written")
    eq(quiet.info()["stdin_bytes"], took)
    data = ALL * 4096 * 5 # 5 MiB both ways
    p = vm.start(["cat"]); out, err, code = p.rest(data); assert hashlib.sha256(out).digest() == hashlib.sha256(data).digest() and (err, code) == (b"", 0)
    eq((p.info()["stdin_bytes"], p.info()["stdout_bytes"]), (len(data), len(data)))


@test()
def survive_unrelated_commands(vm):
    p = vm.start(["cat"]); r = p.io(b"unread", max_bytes=0, wait_ms=5000); eq(r["output_pending"], True)
    daemon = "(setsid sh -c 'sleep 100 & sleep 100' >/dev/null 2>&1 &) ; sleep 100 & "
    before = vm.users()
    for cmd, code, kw in ((daemon + "true", 0, {}), (daemon + "exit 7", 7, {}), (daemon + "sleep 100", 124, {"timeout_ms": 150}), ("kill -9 $$", 137, {}), ("trap '' TERM INT HUP; " + daemon + "exit 4", 4, {})):
        vm.sh(cmd, code, **kw); eq(vm.users(), before) # nothing of the command is left
    eq(vm("exec", cmd="true", cwd="nope")["ok"], False)
    vm.ok("write", path="f", content="1"); vm.ok("edit", path="f", old="1", new="2"); eq(vm.ok("read", path="f")["content"], "2")
    r = vm("exec_many", commands=[{"cmd": "echo 1"}, {"cmd": daemon + "exit 5"}, {"cmd": "echo no"}], atomic=False); eq([s["code"] for s in r["results"]], [0, 5])
    vm.ok("trim"); time.sleep(1.2) # and the automatic trim of an idle guest
    eq(vm.users(), before)
    eq(p.rest(b"!"), (b"unread!", b"", 0))


@test()
def descendants(vm):
    # The end of the root is not the end of the tree: what is left shares the pipes until it exits or the process is closed.
    p = vm.start("(sleep 0.3; echo late) & exit 5"); time.sleep(.1) # nobody was waiting when it ended; the next request tells
    r = p.io(wait_ms=5000); eq((r["running"], r["code"], r["stdout_eof"], r["stdin_closed"]), (False, 5, False, True))
    eq(p.rest(), (b"late\n", b"", 5))
    p = vm.start("setsid sh -c 'echo $$ > hidden; sleep 100 & sleep 100' & until test -s hidden; do sleep 0.01; done; exit 0")
    vm.sh("until test -s hidden; do sleep 0.01; done; kill -0 $(cat hidden)")
    p.close(); vm.sh("! kill -0 $(cat hidden) 2>/dev/null"); eq(vm.users(), 0)
    p = vm.start("setsid sleep 100 & exit 0"); p.io(wait_ms=5000); eq(p.info()["running"], False)
    eq(p.signal("kill")["code"], 0); eq(p.rest(), (b"", b"", 0)) # kill reaches descendants after the root has gone, too
    # Orphans are collected although no request arrives.
    base = vm.users()
    p = vm.start("i=0; while [ $i -lt 200 ]; do (true &); i=$((i+1)); done; touch forked; exec cat"); vm.sh(STOP % "forked"); time.sleep(.1)
    eq(vm.users(), base + 1); eq(p.rest()[2], 0)


@test()
def nothing_left_after_close(vm):
    for i in range(150): # processes die at every moment while the tree is being closed, and the next command must not even see a zombie
        p = vm.start("while :; do (setsid sleep 0.02 &); (true &); sleep 0.005; done"); p.io(wait_ms=i % 8); p.close(); eq(vm.users(), 0)


@test("--mem", "2048") # with less, the guest kernel may have to kill somebody to free memory
def fork_storms_end(vm):
    calm = vm.start(["cat"])
    for _ in range(3):
        base = vm.users()
        p = vm.start("while :; do (while :; do (true & true &) ; done) & sleep 0.02; done"); time.sleep(.15); t = time.monotonic(); p.close(); assert time.monotonic() - t < 4
        eq(vm.users(), base)
        vm.ok("exec", cmd="i=0; while [ $i -lt 30 ]; do (while :; do (true & true &); done) & i=$((i+1)); done; wait", timeout_ms=200)
        eq(vm.users(), base)
    eq(calm.rest(b"calm"), (b"calm", b"", 0))


@test()
def signals_and_pause(vm):
    for action, code in (("interrupt", 130), ("terminate", 143), ("kill", 137)):
        p = vm.start(["sleep", "60"]); p.signal(action); eq(p.rest()[2], code); eq(p.signal(action)["code"], code)
    p = vm.start("trap 'echo caught' INT; echo ready; while :; do sleep 0.05; done"); eq(p.io(wait_ms=5000)["stdout"], b"ready\n")
    p.signal("interrupt"); eq(p.io(wait_ms=5000)["stdout"], b"caught\n"); p.close()
    p = vm.start("(while :; do echo c >> ticks; sleep 0.01; done) & while :; do echo r >> ticks; sleep 0.01; done")
    vm.sh("until test -s ticks; do sleep 0.01; done")
    for _ in range(3):
        r = p.signal("pause"); eq((r["paused"], r["running"]), (True, True)); a = vm.sh("wc -c < ticks; sleep 0.15; wc -c < ticks").split(); eq(a[0], a[1])
        t = time.monotonic(); eq(p.io(wait_ms=5000)["paused"], True); assert time.monotonic() - t < 1 # nothing will happen, so do not wait
        p.signal("pause"); eq(p.signal("resume")["paused"], False); vm.sh("a=$(wc -c < ticks); sleep 0.15; test $(wc -c < ticks) -gt $a")
    p.close()
    p = vm.start("trap 'echo bye; exit 9' TERM; echo ready; while :; do sleep 0.01; done"); eq(p.io(wait_ms=5000)["stdout"], b"ready\n")
    p.signal("pause"); p.signal("terminate"); r = p.io(); eq((r["running"], r["paused"], r["stdout"]), (True, True, b"")) # a handler runs when the process continues
    p.signal("resume"); eq(p.rest(), (b"bye\n", b"", 9)); p.close()
    p = vm.start(["sleep", "60"]); p.signal("pause"); r = p.signal("kill"); eq((r["code"], r["running"], r["paused"]), (137, False, False))
    p = vm.start(["sleep", "60"]); p.signal("pause"); p.close() # both without resuming first
    p = vm.start("sleep 100 & echo $$ > pid; wait"); vm.sh("until test -s pid; do sleep 0.01; done"); p.signal("pause"); vm.sh("kill -9 $(cat pid)") # by somebody else
    end = time.monotonic() + 5
    while p.info()["running"] and time.monotonic() < end: time.sleep(.01)
    eq((p.info()["code"], p.info()["paused"]), (137, False)); p.close()


@test()
def slots_and_ids(vm):
    eq(vm.ok("processes")["processes"], [])
    a = [vm.start("cat") for _ in range(8)]; eq([p.last["slot"] for p in a], [8, 7, 6, 5, 4, 3, 2, 1])
    r = vm("process_start", process=999, cmd="touch ninth"); eq((r["ok"], r["error"]), (False, "all 8 process slots are in use"))
    eq([p["slot"] for p in vm.ok("processes")["processes"]], [1, 2, 3, 4, 5, 6, 7, 8])
    now = [p.io(b"%d" % i, wait_ms=0)["stdout"] for i, p in enumerate(a)]
    for i, p in enumerate(a): eq(now[i] or p.exactly(1), b"%d" % i)
    a[3].close(); a[3].close()
    eq(vm("process_io", process=a[3].id)["error"], "no such process"); eq(vm("process_signal", process=a[3].id, action="kill")["ok"], False)
    r = vm("process_start", process=a[0].id, cmd="touch twice"); eq(r["error"], "process id is in use")
    r = vm("process_start", process=999, slot=1, cmd="touch taken"); eq(r["error"], "process slot is in use")
    n = vm.start("cat", slot=5); eq(n.last["slot"], 5); a[3].close(); eq(n.rest(b"new"), (b"new", b"", 0)) # a stale handle does not reach the new owner
    vm.sh("test ! -e ninth -a ! -e twice -a ! -e taken")
    for p in a: p.close()
    n.close(); eq(vm.ok("processes")["processes"], []); vm.sh("true")


@test()
def bad_requests_start_nothing(vm):
    p = vm.start("cat")
    r = vm("process_start", process=50, argv=["/not/here"]); eq((r["ok"], r["code"], r["stderr"]), (False, 127, "bloodbox: /not/here: not found\n"))
    r = vm("process_start", process=50, argv=["/etc/passwd"], base64=True); eq((r["code"], base64.b64decode(r["stderr"])), (126, b"bloodbox: /etc/passwd: errno 13\n"))
    eq(vm("process_start", process=50, cmd="true", cwd="nope")["error"], "no such cwd")
    for bad in (dict(process=0), dict(process=1 << 48), dict(process=-1), dict(process=True), dict(process="5"), dict(), dict(process=50, slot=9), dict(process=50, slot=-1), dict(process=50, argv=["true"]), dict(process=50, cwd="/etc"),
                dict(process=50, cwd="../root"), dict(process=50, stdin="x"), dict(process=50, shutdown=True), dict(process=50, readline=1), dict(process=50, env={"A": 1}), dict(process=50, timeout_ms=0)):
        r = vm("process_start", cmd="touch bad", **bad); eq((r["ok"], bad), (False, bad))
    for bad in (dict(wait_ms=-1), dict(wait_ms=120001), dict(limit=0), dict(limit=262145), dict(max_bytes=-1), dict(shutdown="yes"), dict(stdin=5), dict(stdin="?", stdin_base64=True), dict(stdin_base64=True), dict(stdin="x" * 262145), dict(process=0)):
        r = vm("process_io", **{"process": p.id, **bad}); eq((r["ok"], str(bad)[:80]), (False, str(bad)[:80]))
    for bad in ({}, {"action": "stop"}, {"action": 3}, {"action": "kill", "timeout_ms": 120001}, {"action": "kill\0"}): eq(vm("process_signal", process=p.id, **bad)["ok"], False)
    for op in ("process", "process_", "process_exec", "processess"): eq(vm(op, process=p.id)["error"], "unknown op")
    vm.sh("test ! -e bad"); eq([x["process"] for x in vm.ok("processes")["processes"]], [p.id]); eq(p.rest(b"fine"), (b"fine", b"", 0))


@test()
def same_isolation_as_a_command(vm):
    look = ("id; grep -E '^(Uid|Gid|Groups|Cap|NoNewPrivs|Seccomp|SigBlk|SigIgn)' /proc/self/status; ls /proc/self/fd | wc -l; ulimit -n; ulimit -c; env | sort | grep -v '^_='; "
            "mount; ls /; umount /proc 2>&1 | wc -l; cat /etc/shadow >/dev/null 2>&1; echo $?; echo x 2>/dev/null >/dev/vport0p1; echo $?; ls /sys/fs/cgroup 2>&1 | wc -l")
    plain = vm.sh(look); assert "uid=1000" in plain and "CapBnd:\t0000000000000000" in plain and "NoNewPrivs:\t1" in plain and "cgroup" not in plain, plain
    p = vm.start(look); out, err, code = p.rest(); eq(out.decode(), plain)
    eq(vm.sh(look), plain) # and an ordinary command next to a live process
    vm.sh("test $(stat -c %u /proc/1) = 0; ! ls /proc/1/fd 2>/dev/null; ! kill -9 1 2>/dev/null; cut -d: -f3 /proc/self/cgroup | grep -qx /cmd")
    p = vm.start("cut -d: -f3 /proc/self/cgroup; (unshare -Urm mount -t cgroup2 none /mnt && echo 0 > /mnt/cgroup.procs) 2>/dev/null || echo contained"); eq(p.rest()[0], b"/7\ncontained\n")


@test("--checkpoints")
def rewind_and_branch(vm):
    p = vm.start("printf output; printf error >&2; touch ready; cat"); vm.sh(STOP % "ready"); p.signal("pause")
    data = ALL * 1024
    r = p.io(data, limit=1, shutdown=True); n = r["input_bytes"]; assert 0 < n < len(data) and not r["stdin_closed"]; eq((r["stdout"], r["stderr"]), (b"o", b"e"))
    saved = vm.ok("processes")["processes"]
    vm.ok("mark")
    for suffix in (b"one", b"two" * 30000, b""):
        eq(vm.ok("processes")["processes"], saved); p.signal("resume")
        eq(p.rest(suffix), (b"utput" + data[:n] + suffix, b"rror", 0))
        p.close(); q = vm.start("echo other", slot=saved[0]["slot"]); eq(q.rest()[0], b"other\n") # another owner of the slot, gone after the rewind
        vm.ok("rewind"); eq(vm("process_io", process=q.id)["error"], "no such process")
    p.signal("kill"); vm.ok("rewind"); vm.ok("unmark"); p.signal("resume"); eq(p.rest(b"end"), (b"utput" + data[:n] + b"end", b"rror", 0))
    # A process that was started after the mark is gone, and one that was closed is back.
    p = vm.start("cat"); vm.ok("mark"); late = vm.start("sleep 60 & cat"); p.close(); vm.ok("rewind")
    eq([x["process"] for x in vm.ok("processes")["processes"]], [p.id, saved[0]["process"]]); late.close(); eq(p.rest(b"back"), (b"back", b"", 0))


@test("--checkpoints")
def running_through_checkpoints(vm):
    # Not paused: the VM stops the process between any two instructions, and it must not notice.
    awk = "awk 'BEGIN { for (i = 0; ; i++) print i }'"
    busy, line = vm.start(awk), lambda i: b"%d\n" % i
    spin = [vm.start("i=0; while :; do i=$((i+1)); done") for _ in range(2)]
    text = b"".join(map(line, range(700000))); at = 0; marks = {}
    def read(n):
        nonlocal at
        got = busy.exactly(n); assert got == text[at:at + n], (at, got[:50]); at += n
    for turn in range(12):
        read(50000 + turn * 777); vm.ok("mark", name=f"m{turn}"); marks[f"m{turn}"] = at
        read(1234); vm.sh("echo $((6*7))"); name = f"m{turn * 5 % (turn + 1)}"; vm.ok("rewind", name=name); at = marks[name]
        read(100000); vm.ok("rewind", name=f"m{turn}"); at = marks[f"m{turn}"]
    for p in spin: eq(p.info()["running"], True); p.close()
    busy.close()


@test("--checkpoints")
def groups_roll_processes_back(vm):
    p = vm.start("while read x; do echo \"$x\" >> seen; echo got $x; done")
    eq(p.io(b"a\n", wait_ms=5000)["stdout"], b"got a\n")
    eq(vm("exec_many", commands=[{"cmd": "kill -9 -1"}, {"cmd": "exit 1"}])["rolled_back"], True) # kills every process of the user, itself included
    eq(p.info()["running"], True); eq(p.io(b"b\n", wait_ms=5000)["stdout"], b"got b\n"); eq(vm.sh("cat seen"), "a\nb\n")
    r = vm.ok("exec_many", commands=[{"cmd": "echo c >> seen"}, {"cmd": "cat seen"}]); eq((r["rolled_back"], r["results"][1]["stdout"]), (False, "a\nb\nc\n"))
    eq(vm.ok("exec_many", commands=[{"cmd": "echo x >> seen"}], dry_run=True)["rolled_back"], True)
    eq(p.rest(b"d\n"), (b"got d\n", b"", 0)); eq(vm.sh("cat seen"), "a\nb\nc\nd\n")


@test("--checkpoints", vms=[("alpine", 1), ("ubuntu", 4)])
def named_snapshots(vm):
    image = vm.p.args[-1]; name = f"proc-{os.getpid()}-{next(ids)}"
    p = vm.start("printf 'in the pipe'; sleep 1000 & touch ready; cat"); vm.sh(STOP % "ready"); eq(p.io(limit=3)["stdout"], b"in ")
    vm.ok("snapshot", name=name)
    try:
        before = vm.ok("processes")["processes"]; p.close()
        for i in range(2):
            with Box(image, "--from", name) as b, Box(image, "--from", name) as c:
                for vm2, text in ((b, b"b"), (c, b"cc")):
                    eq(vm2.ok("processes")["processes"], before); q = Proc(vm2, p.id)
                    vm2.sh("exit 1", 1); r = q.io(text, shutdown=True, wait_ms=5000); eq(r["stdout"][:8], b"the pipe"); q.close(); eq(vm2.ok("processes")["processes"], [])
        vm.ok("restore", name=name); eq(vm.ok("processes")["processes"], before); eq(p.io(wait_ms=5000)["stdout"], b"the pipe"); p.close(); eq(vm("process_io", process=p.id)["ok"], False)
        vm.ok("rewind"); eq(vm.ok("processes")["processes"], before) # to the snapshot this VM came from
    finally: vm.ok("delete", name=name)


@alone
def leaked_write_end():
    """A live process may be handed the stdout of a command. It must neither block the command nor go on after the reply."""
    if not (TOP / "build/images/python.img").exists(): return print("     (skipped: no python image, make dev-images)")
    server = """
import os, socket, array
s = socket.socket(socket.AF_UNIX); s.bind("/tmp/s"); s.listen(); print("up", flush=True)
while True:
    c, _ = s.accept(); m = c.recvmsg(1, 64)[1]; fd = array.array("i", m[0][2])[0]; c.send(b"k")
    try:
        while True: os.write(fd, b"flood" * 800)
    except OSError as e: print(type(e).__name__, flush=True)
"""
    client = "import socket, array\ns = socket.socket(socket.AF_UNIX); s.connect('/tmp/s'); s.sendmsg([b'x'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [1]))]); s.recv(1)\n"
    for cpus in (1, 4):
        with Box("python", "--cpus", str(cpus)) as vm:
            p = vm.start(["python3", "-c", server]); eq(p.io(wait_ms=10000)["stdout"], b"up\n")
            for _ in range(5):
                t = time.monotonic(); r = vm.ok("exec", argv=["python3", "-c", client], limit=1000); eq(r["code"], 0); assert time.monotonic() - t < 3
                eq(p.io(wait_ms=10000)["stdout"], b"BrokenPipeError\n")


@alone
def three_pipes_under_pressure():
    """The child fills both output pipes before it reads any input."""
    if not (TOP / "build/images/python.img").exists(): return print("     (skipped: no python image, make dev-images)")
    program = """
import os
def send(fd, b):
    while b: b = b[os.write(fd, b):]
send(1, b'O' * 300000); send(2, b'E' * 300000)
while part := os.read(0, 32768): send(1, part); send(2, part.translate(bytes(reversed(range(256)))))
raise SystemExit(24)
"""
    data = ALL * 12289
    for cpus in (1, 4):
        with Box("python", "--cpus", str(cpus)) as vm:
            out, err, code = vm.start(["python3", "-u", "-c", program]).rest(data)
            assert out == b"O" * 300000 + data and err == b"E" * 300000 + bytes(reversed(ALL)) * 12289; eq(code, 24)


@alone
def end_of_the_session():
    """The VM ends with its host process, whatever is still running in it, also when a persistent disk has to be flushed first."""
    disk = TOP / f"build/tmp/proc-{os.getpid()}.img"
    try:
        with Box("alpine", "--disk", str(disk)) as vm:
            vm.start("trap '' TERM; while :; do echo x >> log; done"); vm.sh("until test -s log; do sleep 0.01; done"); t = time.monotonic()
        eq(vm.p.returncode, 0); assert time.monotonic() - t < 8
        with Box("alpine", "--disk", str(disk)) as vm: eq(vm.ok("processes")["processes"], []); vm.sh("test -s log; ! grep -qv '^x$' log")
    finally: disk.unlink(missing_ok=True)


def main():
    want = sys.argv[1:]
    runs = [r for r in RUNS if not want or r[0] in want]
    before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1800:], time.time() - t
    with cf.ThreadPoolExecutor(6) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests, {bad} failed"); sys.exit(bool(bad))


main()
