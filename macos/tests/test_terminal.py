#!/usr/bin/env python3
"""The terminal against real VMs: python3 -I tests/test_terminal.py [TEST...]
On Alpine and Ubuntu, booted with one and with four virtual CPUs and started from the prepared snapshot; interactive Python and Node on their images when these are there."""
import array, base64, concurrent.futures as cf, hashlib, json, os, pathlib, random, socket, subprocess, sys, tempfile, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
HAVE = [i for i in ("python", "node") if (TOP / f"build/images/{i}.img").exists()]
STARTS = {"1": ("--cpus", "1"), "4": ("--cpus", "4"), "snapshot": ("--snapshot",)}
FIELDS = {"ok", "code", "running", "input_bytes", "stdout", "stdout_bytes", "stderr"}
RUNS = []
b64 = lambda b: base64.b64encode(b).decode()


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    def __init__(self, image, *opts, fds=()):
        self.image = image; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()])
        end.close(); self.dog = threading.Timer(90, self.p.kill); self.dog.start()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def no(self, op, **kw): r = self(op, **kw); assert not r["ok"] and "error" in r and "code" not in r, (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0): r = self.ok("exec", cmd=cmd); eq((r["code"], cmd), (code, cmd)); return r["stdout"]
    def state(self): return self.ok("info")["state"]

    def term(self, op="term_io", data=None, **kw):
        """Checks what every reply about the terminal must satisfy. Output comes back as bytes."""
        if data is not None: kw |= {"stdin": b64(data), "stdin_base64": True}
        r = self.ok(op, base64=True, **kw); eq(set(r), FIELDS); r["stdout"] = base64.b64decode(r["stdout"], validate=True)
        eq((len(r["stdout"]), r["stderr"]), (r["stdout_bytes"], "")); assert r["stdout_bytes"] <= kw.get("limit", 16384) and 0 <= r["input_bytes"] <= len(data or b"") and not (r["running"] and r["code"]), r
        return r
    def open(self, cmd, **kw): return self.term("term_open", **({"cmd": cmd} if isinstance(cmd, str) else {"argv": cmd}), **kw)
    def until(self, want, first=None, **kw):
        """All output up to and including want. More than that is a failure."""
        r = first or self.term(**kw); out = r["stdout"]; end = time.time() + 20
        while want not in out: assert r["running"] and time.time() < end, (want, out[-500:], r); r = self.term(wait_ms=1000); out += r["stdout"]
        assert out.endswith(want), (want, out[-500:]); return out
    def seen(self, want, **kw):
        """The same with anything after it, for programs that edit their line."""
        r = self.term(**kw); out = r["stdout"]; end = time.time() + 20
        while want not in out: assert r["running"] and time.time() < end, (want, out[-500:], r); r = self.term(wait_ms=1000); out += r["stdout"]
    def rest(self, first=None, code=0, **kw):
        """Everything up to the end of the command, and its status."""
        r = first or self.term(wait_ms=5000, **kw); out = [r["stdout"]]; end = time.time() + 15
        while r["running"]: assert time.time() < end, out[-3:]; r = self.term(**{"wait_ms": 5000, **kw}); out.append(r["stdout"])
        out = b"".join(out); eq((r["code"], out[-300:] if r["code"] != code else 0), (code, 0)); eq(self.state(), "ready"); return out
    def script(self, cmd, code=0, **kw): return self.rest(self.open(cmd, wait_ms=5000, **kw), code)
    def sleepers(self): return sorted(self.sh("for p in $(grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null); do tr '\\0' ' ' < ${p%comm}cmdline; echo; done").split("\n")[:-1])

    def template(self):
        n = self.ok("template")["fd_count"]; _, ctl, _, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(64)); fds = list(array.array("i", b"".join(c[2] for c in ctl))); eq(len(fds), n); return fds
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); rc = self.p.wait(20); self.p.stdout.close(); self.sock.close(); self.dog.cancel()
        if not a[0]: eq((rest, rc), (b"", 0))


def test(f):
    def one(image, start):
        with Box(image, *STARTS[start]) as vm: f(vm)
    RUNS.extend((f.__name__, f"{image}/{start}", lambda image=image, start=start: one(image, start)) for image in ("alpine", "ubuntu") for start in STARTS); return f
def alone(f): RUNS.append((f.__name__, "", f)); return f


@test
def like_a_command_on_a_terminal(vm):
    vm.sh("mkdir d; grep -E '^(Uid|Gid|Groups|Cap|NoNewPrivs)' /proc/self/status > want; env | sort | grep -vE '^(_|SHLVL|OLDPWD|PWD)=' >> want; ulimit -n >> want")
    me = "grep -E '^(Uid|Gid|Groups|Cap|NoNewPrivs)' /proc/self/status > got; env | sort | grep -vE '^(_|SHLVL|OLDPWD|PWD|TERM)=' >> got; ulimit -n >> got"
    eq(vm.script(me), b""); vm.sh("cmp want got; grep -q 'NoNewPrivs:.1' got; grep -q 'CapEff:.0000000000000000' got")
    eq(vm.script("echo $(tty); test -t 0 && test -t 1 && test -t 2 && echo x > /dev/tty; echo y > /dev/stdout; echo z >&2; stat -c '%U %a' $(tty)"), b"/dev/pts/0\r\nx\r\ny\r\nz\r\n" + (vm.sh("id -un").strip() + " 620\r\n").encode())
    vm.until(b"in", vm.open("printf in; exec sleep 77")); vm.ok("mark"); vm.ok("term_close"); vm.ok("rewind"); vm.ok("unmark"); vm.ok("term_close"); eq(vm.script("ls /proc/self/fd | cat").split(), [b"0", b"1", b"2", b"3"]) # 3: the directory
    eq(vm.script("echo $TERM $FOO $PWD; ps -o pid,sid,tty 2>/dev/null >/dev/null; exit 3", code=3, cwd="d", env={"FOO": "a b"}), b"xterm-256color a b /workspace/d\r\n"); eq(vm.script("echo $TERM", env={"TERM": "dumb"}), b"dumb\r\n")
    eq(vm.script(["echo", "$HOME", "é"]), "$HOME é\r\n".encode()); eq(vm.script("read -r a; read -r b; echo \"$b$a\"", data=b"1\n2\n")[-4:], b"21\r\n")
    for argv, code, say in ((["nope"], 127, b"bloodbox: nope: not found\r\n"), (["./want"], 126, b"bloodbox: ./want: errno 13\r\n")): eq(vm.script(argv, code), say)
    vm.script("kill -9 $$", 137); vm.script("kill -TERM $$", 143); vm.script("exit 255", 255); eq(vm.script("true"), b"")
    r = vm.ok("term_open", cmd="stty -echo; echo é; printf '\\377'; read x", id=5, wait_ms=0); eq((r["id"], r["running"]), (5, True)); out = r["stdout"]
    while not out.endswith("\ufffd"): r = vm.ok("term_io", wait_ms=1000); out += r["stdout"]
    eq((out, r.get("lossy")), ("é\r\n\ufffd", True)); vm.ok("term_close")


@test
def size(vm):
    eq(vm.script("stty size"), b"24 80\r\n"); eq(vm.script("stty size", rows=0, cols=0), b"24 80\r\n"); eq(vm.script("stty size", rows=500, cols=300), b"500 300\r\n"); eq(vm.script("stty size", rows=65535, cols=65535), b"65535 65535\r\n") if vm.image == "ubuntu" else None
    vm.until(b"ready", vm.open("trap 'stty size' WINCH; stty -echo; printf ready; while :; do read -r x && eval \"$x\"; done", rows=23, cols=108))
    eq(vm.until(b"23 108\r\n", data=b"stty size\n"), b"23 108\r\n"); vm.until(b"42 140\r\n", rows=42, cols=140, data=b"\n") # the trap may wait for the end of read
    vm.term(rows=0, cols=0, wait_ms=0); eq(vm.until(b"42 140\r\n", data=b"stty size\n"), b"42 140\r\n")
    for bad in ({"rows": 5}, {"cols": 5}, {"rows": 0, "cols": 5}, {"rows": 5, "cols": 0}, {"rows": -1, "cols": 5}, {"rows": 65536, "cols": 5}, {"rows": 5, "cols": 70000}, {"rows": "5", "cols": 5}, {"rows": True, "cols": True}): eq(vm.no("term_io", stdin="exit\n", **bad)["running"], True)
    eq(vm.until(b"42 140\r\n", data=b"stty size\n"), b"42 140\r\n"); vm.no("term_io", rows=5.5, cols=5); eq(vm.state(), "terminal"); vm.ok("term_close")


@test
def keys(vm):
    vm.until(b"running", vm.open("trap 'echo interrupted; exit 8' INT; printf running; while :; do sleep 1; done")); assert b"interrupted" in vm.rest(vm.term(data=b"\x03", wait_ms=5000), 8)
    # An interactive shell with job control goes on when what runs in the foreground is interrupted, stopped or ends.
    vm.open(["/bin/sh", "-i"], env={"PS1": "$ "}); vm.seen(b"=ready", data=b"x=ready; echo =$x\n")
    vm.seen(b"=go", data=b"x=go; echo =$x; sleep 1000\n"); time.sleep(.1); vm.term(data=b"\x03"); vm.seen(b"=st130", data=b"echo =st$?\n")
    vm.seen(b"=go", data=b"echo =$x; sleep 1001\n"); time.sleep(.1); vm.seen(b"topped", data=b"\x1a"); vm.seen(b"=still", data=b"x=still; echo =$x\n")
    r = vm.term(data=b"kill -9 %1; sleep .1; exit 4\n"); vm.rest(r if not r["running"] else None, 4); eq(vm.sleepers(), [])
    vm.until(b"in", vm.open("stty -echo; printf in; cat; echo out")); eq(vm.until(b"line\r\n", data=b"line\n"), b"line\r\n"); eq(vm.rest(vm.term(data=b"\x04", wait_ms=5000)), b"out\r\n") # end of file
    vm.until(b"in", vm.open("stty -echo; printf in; cat")); vm.rest(vm.term(data=b"\x1c", wait_ms=5000), 131)
    vm.until(b"in", vm.open("stty raw -echo; printf in; head -c 4 | od -An -tx1 | tr -d ' \\n'")); eq(vm.rest(vm.term(data=b"\x03\x04\x1a\x00", wait_ms=5000)), b"03041a00") # raw: only bytes


@test
def no_output_is_lost(vm):
    data = random.Random(4).randbytes(1_500_003); vm.ok("write", path="f", content=b64(data), encoding="base64"); seen = set()
    for limit in (262144, 5000):
        n = len(data) if limit > 5000 else 200_003; r = vm.open(f"stty raw; head -c {n} f; exit 7", limit=limit, wait_ms=0); out = [r["stdout"]]
        while r["running"]: seen.add(r["stdout_bytes"] == limit); r = vm.term(limit=limit, wait_ms=random.choice((0, 5, 1000))); out.append(r["stdout"])
        eq((r["code"], hashlib.sha256(b"".join(out)).digest()), (7, hashlib.sha256(data[:n]).digest()))
    eq(seen, {True, False}); vm.no("term_io")
    # What is in the terminal when the command ends is kept, however long nobody asks, also what a child wrote. The terminal is open until all of it is delivered.
    r = vm.open("stty raw; (head -c 3000 f; setsid sleep 1000) & sleep .1; tail -c 9000 f; exit 5", limit=1, wait_ms=0); time.sleep(.5); out = r["stdout"]; polls = 0
    while r["running"]: eq(vm.state(), "terminal"); r = vm.term(limit=700, wait_ms=0); out += r["stdout"]; polls += 1
    eq((r["code"], out == data[:3000] + data[-9000:]), (5, True)); assert polls > 15; eq((vm.state(), vm.sleepers()), ("ready", []))
    vm.open("yes", wait_ms=0); eq({vm.term(limit=9999, wait_ms=5000)["stdout_bytes"] for _ in range(30)} <= set(range(1, 10000)), True); start = time.time(); vm.ok("term_close"); assert time.time() - start < 2
    eq(vm.sh("grep -l '^yes' /proc/[0-9]*/comm 2>/dev/null | wc -l").strip(), "0")


@test
def input_is_counted(vm):
    data = random.Random(5).randbytes(700_001); want = hashlib.sha256(data).hexdigest()
    vm.until(b"in", vm.open(f"stty raw -echo; printf in; head -c {len(data)} | sha256sum")); sent, parts = 0, 0; out = b""
    while sent < len(data): r = vm.term(data=data[sent:sent + random.choice((1, 3000, 400_000))], wait_ms=random.choice((0, 1, 50))); sent += r["input_bytes"]; out += r["stdout"]; parts += 1
    eq((out + (vm.rest() if r["running"] else b"")).split()[0].decode(), want); assert parts > 1
    # Nobody reads: only what fits is taken, the wait is kept, and what was taken arrives.
    vm.until(b"in", vm.open("stty raw -echo; printf in; while [ ! -e go ]; do sleep .05; test $((i = i + 1)) -gt 30 && break; done; head -c 9000 > got; echo done")); start = time.time(); r = vm.term(data=data[:1 << 20], wait_ms=200)
    assert .19 < time.time() - start < .6 and 9000 < r["input_bytes"] < 200_000, r; vm.rest(vm.term(wait_ms=5000)); eq(vm.sh("sha256sum < got").split()[0], hashlib.sha256(data[:9000]).hexdigest())
    r = vm.open("exit 3", data=b"x" * 500_000, wait_ms=5000); assert r["input_bytes"] < 500_000; vm.rest(r, 3)


@test
def waits(vm):
    def timed(f): t = time.time(); r = f(); return r, time.time() - t
    vm.until(b"in", vm.open("stty -echo; printf in; while read -r x; do eval \"$x\"; done"))
    r, t = timed(lambda: vm.term(wait_ms=300)); assert r["running"] and .29 < t < .6, t
    r, t = timed(lambda: vm.term(wait_ms=0)); assert t < .1, t
    r, t = timed(lambda: vm.term(data=b"sleep .3; printf late\n", wait_ms=20000)); assert r["stdout"] == b"late" and .29 < t < 1, (r, t)
    r, t = timed(lambda: vm.term(data=b"sleep .3; exit 6\n", wait_ms=120000)); eq((r["running"], r["code"]), (False, 6)); assert .29 < t < 1, t
    # A program that has let go of its terminal still runs, and one that comes back to it is heard.
    r = vm.open("exec 3>&2 </dev/null >/dev/null 2>&1; exec 3>&-; sleep .3; echo back > /dev/tty; sleep .2; exit 2", wait_ms=50); eq((r["running"], r["stdout"]), (True, b"")); eq(vm.rest(code=2), b"back\r\n")


@test
def what_ends_with_it(vm):
    vm.ok("process_start", process=1, cmd="echo up; exec cat"); vm.ok("process_start", process=2, cmd="exec sleep 500"); vm.ok("shell", source="v=1; sleep 501 &"); other = vm.sleepers(); eq(len(other), 2)
    tree = "sleep 1000 & setsid sleep 1001 & (trap '' HUP TERM; setsid sleep 1002 & ) ; nohup sleep 1003 >/dev/null 2>&1 & sleep .1; "
    for end, code in (("exit 9", 9), ("kill -9 $$", 137)): vm.script(tree + end, code); eq(vm.sleepers(), other)
    vm.until(b"in", vm.open(tree + "printf in; exec sleep 1004")); eq(vm.ok("term_close"), {"ok": True, "code": 0, "running": False, "input_bytes": 0, "stdout": "", "stdout_bytes": 0, "stderr": ""}); eq((vm.sleepers(), vm.state()), (other, "ready"))
    vm.ok("term_close"); eq(vm.ok("shell", source="echo $v")["stdout"], "1\n"); out = "".join(vm.ok("process_io", process=1, stdin="" if i else "x", wait_ms=50)["stdout"] for i in range(4)); eq(out, "up\nx")
    for i in range(3, 9): vm.ok("process_start", process=i, cmd="exec cat") # apart from the eight slots
    vm.until(b"in", vm.open("printf in; cat")); vm.ok("term_close"); eq([p["running"] for p in vm.ok("processes")["processes"]], [True] * 8); vm.ok("cell_close")
    for i in range(1, 9): vm.ok("process_close", process=i)
    eq(vm.sleepers(), []); eq(vm.script("echo last"), b"last\r\n"); eq(vm.sh("ls /dev/pts"), "ptmx\n") # not one left


@test
def nothing_else_meanwhile(vm):
    vm.sh("echo x > f"); vm.ok("process_start", process=1, cmd="exec cat"); vm.until(b"in", vm.open("stty -echo; printf in; read x; echo $x")); w = "echo y > f; touch ran"
    for op, kw in (("exec", {"cmd": w}), ("exec_many", {"commands": [{"cmd": w}]}), ("run_steps", {"steps": [{"op": "exec", "cmd": w}]}), ("trial", {"language": "exec", "cmd": w}), ("shell", {"source": w}), ("python", {"source": "1"}), ("cell_close", {}), ("read", {"path": "f"}), ("read_many", {"paths": ["f"]}), ("write", {"path": "f", "content": "y"}),
                   ("edit", {"path": "f", "old": "x", "new": "y"}), ("trim", {}), ("processes", {}), ("process_start", {"process": 2, "cmd": w}), ("process_io", {"process": 1}), ("process_signal", {"process": 1, "action": "kill"}), ("process_close", {"process": 1}), ("term_open", {"cmd": w}), ("term_nothing", {})):
        r = vm.no(op, **kw); assert op == "term_nothing" or (r["errno"], "terminal" in r["error"], r.get("running", True)) == (16, True, True), (op, r)
    vm.ok("ping"); eq((vm.state(), vm.ok("info")["pty"]), ("terminal", True)); eq(vm.rest(vm.term(data=b"yes\n", wait_ms=5000)), b"yes\r\n"); eq((vm.sh("cat f; test ! -e ran"), vm.state()), ("x\n", "ready")); assert vm.ok("process_io", process=1)["running"]


@test
def nothing_is_reinterpreted(vm):
    c = {"cmd": "touch ran"}
    for kw in ({}, {**c, "argv": ["ls"]}, {"argv": []}, {"argv": "ls"}, {"cmd": 5}, {"script": "touch ran"}, {**c, "timeout_ms": 50}, {**c, "capture": "head"}, {**c, "forked": False}, {**c, "source": "x"}, {**c, "wait_ms": -1}, {**c, "wait_ms": 120001}, {**c, "wait_ms": "5"}, {**c, "limit": 0}, {**c, "limit": 262145}, {**c, "rows": 5}, {**c, "rows": 65536, "cols": 65536}, {**c, "cwd": "../"}, {**c, "cwd": "/tmp"}, {**c, "cwd": "a/../.."},
               {**c, "cwd": "none"}, {**c, "cwd": 1}, {**c, "env": ["A"]}, {**c, "stdin": 1}, {**c, "stdin_base64": True}, {**c, "stdin": "*", "stdin_base64": True}, {**c, "stdin": "x", "stdin_base64": 1}, {**c, "base64": 1}, {**c, "stdin": "x" * (1 << 20) + "y"}): eq((vm.no("term_open", **kw)["running"], vm.state()), (False, "ready"))
    for kw in ({}, {"stdin": "x"}, {"rows": 5, "cols": 5}): eq(vm.no("term_io", **kw)["errno"], 25)
    vm.no("term_close", stdin="x"); vm.sh("test ! -e ran; ls -A | wc -l | grep -qx 0"); vm.until(b"in", vm.open("stty -echo; printf in; read x; test -z \"$x\""))
    for kw in ({"stdin": 1}, {"stdin": "x", "cmd": "ls"}, {"stdin": "x", "cwd": "."}, {"stdin": "x", "env": {}}, {"stdin": "x", "wait_ms": 120001}, {"stdin": "x", "limit": 0}, {"stdin": "x", "base64": "no"}, {"stdin": "x", "stdin_base64": True}, {"stdin_base64": True}, {"stdin": "x", "timeout_ms": 1}): eq(vm.no("term_io", **kw)["running"], True)
    vm.rest(vm.term(data=b"\n", wait_ms=5000))


@test
def checkpoints_contain_it(vm):
    ask = "stty -echo; printf ready; read -r x; printf %s \"$x\" > result; printf 'ok %s' \"$x\"; exit 3"; name = f"term-{os.getpid()}-{random.getrandbits(40)}"
    def answer(b, x): eq(b.rest(b.term(data=x.encode() + b"\n", wait_ms=5000), 3), b"ok " + x.encode()); eq(b.sh("cat result"), x)
    vm.ok("mark", name="before"); vm.ok("process_start", process=1, cmd="exec cat"); vm.until(b"ready", vm.open(ask, rows=9, cols=99)); vm.ok("mark"); vm.ok("mark", name="inner"); vm.ok("snapshot", name=name); fds = vm.template()
    try:
        boxes = [Box(vm.image, "--from", name), Box(vm.image, "--from", name), Box(vm.image, fds=fds), Box(vm.image, fds=fds)]
        try:
            for b in boxes: eq(b.state(), "terminal"); b.no("exec", cmd="touch result")
            for i, b in enumerate(boxes): answer(b, f"branch{i}"); eq(b.state(), "ready"); b.ok("rewind"); eq(b.state(), "terminal"); answer(b, f"again{i}"); b.ok("process_close", process=1)
        finally:
            for b in boxes: b.__exit__(None)
        answer(vm, "parent"); eq(vm.sh("cat result"), "parent"); vm.ok("rewind", name="inner"); answer(vm, "inner"); vm.ok("rewind"); vm.ok("term_close"); eq(vm.state(), "ready"); vm.ok("restore", name=name); answer(vm, "restored")
        vm.ok("rewind"); eq(vm.state(), "terminal"); vm.ok("rewind", name="before"); eq((vm.state(), vm.ok("processes")["processes"]), ("ready", [])); vm.no("term_io"); vm.sh("test ! -e result"); vm.ok("rewind"); answer(vm, "last")
        for m in (None, "inner", "before"): vm.ok("unmark", **({"name": m} if m else {}))
        # Unread output, input that nobody has read yet, and a command that has ended are in it too.
        vm.open("stty raw -echo; seq 2000; printf '|'; sleep .3; head -c 5000 | wc -c; exit 4", limit=1, wait_ms=5000); vm.term(data=b"i" * 5000, limit=1, wait_ms=0); time.sleep(.1); vm.ok("mark"); want = "".join(f"{i}\n" for i in range(1, 2001)).encode()[2:] + b"|5000\n"
        got = [vm.rest(limit=4000, code=4)]; vm.ok("rewind"); got.append(vm.rest(code=4)); vm.ok("rewind"); time.sleep(.6); vm.ok("unmark"); vm.ok("mark"); got.append(vm.rest(code=4, limit=1000)); vm.ok("rewind"); eq(vm.state(), "terminal"); got.append(vm.rest(code=4)); eq([g.replace(b"\r", b"")[-5000:] == want[-5000:] and g.count(b"\n") >= 1998 for g in got], [True] * 4)
    finally:
        for fd in fds: os.close(fd)
        vm.ok("delete", name=name)


@alone
def a_persistent_disk():
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        def session(*reqs): p = subprocess.run([BB, "serve", "--disk", f"{d}/disk", "alpine"], input="".join(json.dumps(r) + "\n" for r in reqs), capture_output=True, text=True, timeout=30); eq((p.returncode, p.stderr), (0, "")); return [json.loads(x) for x in p.stdout.splitlines()]
        r = session({"op": "term_open", "cmd": "echo kept > f; echo on; trap '' HUP TERM; while :; do echo x >> g; sleep .01; done", "wait_ms": 2000}, {"op": "term_io", "wait_ms": 100}); eq([x["running"] for x in r], [True, True]) # still open at the end of the session
        eq(session({"op": "exec", "cmd": "cat f; test -s g"}, {"op": "term_open", "cmd": "cat f", "wait_ms": 2000})[1]["stdout"], "kept\r\n")


@alone
def interactive_languages():
    for image in HAVE:
        for start in STARTS:
            with Box(image, *STARTS[start]) as vm:
                if image == "python":
                    vm.until(b">>> ", vm.open(["python3", "-q", "-i"], env={"PYTHON_BASIC_REPL": "1", "TERM": "dumb"})); vm.until(b"\n42\r\n>>> ", data=b"6 * 7\n"); vm.term(data=b"import time; time.sleep(1000)\n"); time.sleep(.3); vm.until(b"KeyboardInterrupt\r\n>>> ", data=b"\x03"); vm.ok("mark")
                    for _ in range(2): vm.rest(vm.term(data=b"import os; os._exit(5)\n", wait_ms=5000), 5); vm.ok("rewind")
                    vm.until(b"\n8\r\n>>> ", data=b"_ // 5\n")
                else:
                    vm.until(b"> ", vm.open(["node", "-i"], env={"TERM": "dumb"})); vm.until(b"\n42\r\n> ", data=b"6 * 7\n"); vm.ok("mark"); vm.rest(vm.term(data=b"process.exit(5)\n", wait_ms=5000), 5); vm.ok("rewind"); vm.until(b"\n43\r\n> ", data=b"_ + 1\n")
                vm.ok("term_close"); vm.ok("shell", source="v=1")


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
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
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests on {', '.join(['alpine', 'ubuntu'] + HAVE)}, {bad} failed"); sys.exit(bool(bad))


main()
