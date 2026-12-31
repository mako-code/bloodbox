#!/usr/bin/env python3
"""Private templates and trials against real VMs: python3 -I tests/test_templates.py [TEST...]
Tests that take a VM run on Alpine and Ubuntu, with one and with four virtual CPUs."""
import array, base64, concurrent.futures as cf, fcntl, itertools, json, os, pathlib, signal, socket, subprocess, sys, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
VMS = [(image, cpus) for image in ("alpine", "ubuntu") for cpus in (1, 4)]
ALL = bytes(range(256))
RUNS, ids = [], itertools.count(1)


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    """A VM with the controller's end of a template socket."""
    def __init__(self, image, *opts, fds=(), socket_fd=True, err=None, home=None):
        self.image, env, give = image, dict(os.environ, **({"BLOODBOX_HOME": str(home)} if home else {})), list(fds)
        self.sock = None
        if socket_fd:
            self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
            env["BLOODBOX_TEMPLATE_CHAN_FD"] = str(end.fileno()); give.append(end.fileno())
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env=env, pass_fds=give)
        if socket_fd: end.close()

    def send(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush()
    def get(self): return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): self.send(op, **kw); return self.get()
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r

    def sh(self, cmd, code=0, **kw):
        r = self.ok("exec", cmd=cmd, **kw); eq((r["code"], cmd), (code, cmd)); return r["stdout"]

    def recv(self):
        data, ctl, flags, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(16 * 4)); assert not flags & socket.MSG_CTRUNC
        fds = array.array("i", b"".join(c[2] for c in ctl)); eq((data, [(c[0], c[1]) for c in ctl]), (b"T", [(socket.SOL_SOCKET, socket.SCM_RIGHTS)])); return list(fds)

    def template(self):
        r = self.ok("template"); fds = self.recv(); eq(r, {"ok": True, "fd_count": len(fds)}); assert 3 <= len(fds) <= 7; return Template(self.image, fds)

    def silent(self): # nothing was sent
        self.sock.setblocking(False)
        try: got = self.sock.recv(16)
        except BlockingIOError: self.sock.settimeout(5); return
        raise AssertionError(got)

    def io(self, id, data=b"", **kw):
        r = self.ok("process_io", process=id, base64=True, stdin=base64.b64encode(data).decode(), stdin_base64=True, **kw)
        r["stdout"], r["stderr"] = (base64.b64decode(r[k]) for k in ("stdout", "stderr")); return r

    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); self.rc = self.p.wait(20); self.p.stdout.close()
        if self.sock: self.sock.close()
        if not a[0]: eq((rest, self.rc), (b"", 0))


class Template:
    def __init__(self, image, fds): self.image, self.fds = image, fds
    def box(self, *opts, **kw): return Box(self.image, *opts, fds=self.fds, **kw)
    def close(self):
        for fd in self.fds: os.close(fd)
        self.fds = []
    def __enter__(self): return self
    def __exit__(self, *a): self.close()


def test(*opts, vms=VMS):
    def add(f):
        def one(image, cpus):
            with Box(image, "--cpus", str(cpus), *opts) as vm: f(vm)
        RUNS.extend((f.__name__, f"{image}/{cpus}", lambda image=image, cpus=cpus: one(image, cpus)) for image, cpus in vms); return f
    return add


def alone(f): RUNS.append((f.__name__, "", f)); return f


@test()
def branches_are_independent(vm):
    vm.sh("echo base > f; echo ram > /tmp/r; mkdir d; head -c 5000000 /dev/urandom > big; md5sum big > sum; sync")
    with vm.template() as t:
        for fd in t.fds:
            eq(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
            for bad in (lambda: os.write(fd, b"x"), lambda: os.ftruncate(fd, 0)):
                try: bad()
                except OSError: continue
                raise AssertionError("a template can be changed")
        for fd in t.fds[:2] + t.fds[3:]: eq(os.fstat(fd).st_nlink, 0) # no name anywhere
        before = [os.fstat(fd)[:2] + (os.fstat(fd).st_size, os.fstat(fd).st_mtime_ns) for fd in t.fds]
        vm.sh("echo source > f; echo source > /tmp/r; rm big; dd if=/dev/urandom of=other bs=1048576 count=20 2>/dev/null; sync")
        for turn in range(2): # the second round starts after everything of the first, and its changes, is gone
            boxes = [t.box() for _ in range(4)]
            try:
                for i, b in enumerate(boxes):
                    r = b.ok("info"); eq((r["start"], r["state"], r["templates"], r["trial"], r["cpus"]), ("template", "ready", True, True, vm.ok("info")["cpus"]))
                    eq(b.sh("cat f /tmp/r; md5sum -c sum"), "base\nram\nbig: OK\n"); b.sh(f"echo {i} > f; echo {i} > /tmp/r; rm big; echo {i} > d/x; sync")
                for i, b in enumerate(boxes): eq(b.sh("cat f /tmp/r d/x; ls"), f"{i}\n{i}\n{i}\nd\nf\nsum\n")
                eq(len({b.sh("od -An -tx1 -N16 /dev/urandom; cat /proc/sys/kernel/random/uuid") for b in boxes}), 4)
            finally:
                for b in boxes: b.__exit__(None)
        eq(vm.sh("cat f /tmp/r; ls"), "source\nsource\nd\nf\nother\nsum\n")
        eq([os.fstat(fd)[:2] + (os.fstat(fd).st_size, os.fstat(fd).st_mtime_ns) for fd in t.fds], before)


@test()
def processes_travel_with_a_template(vm):
    vm.ok("process_start", process=7, cmd="printf unread; printf err >&2; sleep 1000 & touch ready; cat"); vm.sh("until test -e ready; do sleep 0.01; done")
    eq(vm.io(7, limit=2)["stdout"], b"un"); vm.ok("process_start", process=8, cmd="i=0; while :; do i=$((i+1)); done")
    took = vm.io(7, ALL * 1024, max_bytes=0)["input_bytes"]; assert 0 < took; before = vm.ok("processes")["processes"]
    t = vm.template(); vm.ok("process_close", process=7); vm.ok("process_close", process=8); vm.__exit__(None); vm.p = subprocess.Popen(["true"], stdin=-1, stdout=-1); vm.sock = None # the source is gone
    a, b = t.box(), t.box(); t.close() # and so are the controller's descriptors
    for x, end in ((a, b"A"), (b, b"BB" * 3000)):
        got = x.ok("processes")["processes"]; eq([p["process"] for p in got], [8, 7]); eq([(p["pid"], p["stdin_bytes"]) for p in got], [(p["pid"], p["stdin_bytes"]) for p in before])
        out, err, data, stop = b"", b"", end, time.monotonic() + 20
        while time.monotonic() < stop:
            r = x.io(7, data, shutdown=True, wait_ms=500, limit=262144); data = data[r["input_bytes"]:]; out += r["stdout"]; err += r["stderr"]
            if not r["running"] and not r["stdout"] and not r["stderr"]: break # its child still holds the pipes open
        x.ok("process_close", process=7); eq((len(out), len(err)), (4 + took + len(end), 1)); eq((out, err), (b"read" + (ALL * 1024)[:took] + end, b"r")); x.ok("process_close", process=8); x.sh("true")
    a.__exit__(None); b.__exit__(None)


@test(vms=[("alpine", 4), ("ubuntu", 1)])
def generations(vm):
    """Templates of templates, with little and with much data on disk, while earlier ones are closed and their VMs are gone."""
    box, keep = vm, []
    for g in range(5):
        box.sh(f"echo {g} >> log; dd if=/dev/urandom of=f{g} bs=1048576 count={(3, 40, 2, 45, 1)[g]} 2>/dev/null; md5sum f{g} >> sums; sync"); t = box.template()
        if box is not vm: box.__exit__(None)
        n = t.box(); keep.append(t.box()); t.close(); box = n
        eq(box.sh("md5sum -c sums | grep -c OK; cat log"), f"{g + 1}\n" + "".join(f"{i}\n" for i in range(g + 1)))
    box.sh("rm f*; sync"); box.__exit__(None)
    for g, k in enumerate(keep): eq(k.sh("md5sum -c sums | grep -c OK; cat log"), f"{g + 1}\n" + "".join(f"{i}\n" for i in range(g + 1))); k.__exit__(None)


@test()
def next_to_marks_and_named_snapshots(vm):
    name = f"tpl-{os.getpid()}-{next(ids)}"; vm.sh("echo 1 > f"); vm.ok("mark"); vm.sh("echo 2 > f"); vm.ok("snapshot", name=name)
    try:
        vm.sh("echo 3 > f"); t = vm.template(); r = vm.ok("rewind"); assert isinstance(r["elapsed_us"], int) and 100 < r["elapsed_us"] < 10**6, r; eq(vm.sh("cat f"), "1\n"); vm.ok("restore", name=name); eq(vm.sh("cat f"), "2\n")
        with t.box() as b:
            eq(b("rewind", name="mark")["ok"], False) # marks stay with the session
            eq(b.sh("cat f"), "3\n"); b.ok("mark"); b.sh("echo 4 > f"); b.ok("rewind"); eq(b.sh("cat f"), "3\n"); b.ok("snapshot", name=name + "b")
        t.close()
        with Box(vm.image, "--from", name + "b") as c, c.template() as u, u.box() as d: eq((c.sh("cat f"), d.sh("cat f"), d.ok("info")["start"]), ("3\n", "3\n", "template"))
    finally: vm("delete", name=name); vm("delete", name=name + "b")


@test()
def rewind_to_the_template(vm):
    """Without a mark, rewind goes to where the VM came from, like with --from NAME."""
    name = f"tpl-{os.getpid()}-{next(ids)}"; eq(vm("rewind")["error"], "no such mark"); vm.sh("echo t > f; dd if=/dev/urandom of=big bs=1048576 count=9 2>/dev/null; md5sum big > sum; sync"); vm.ok("process_start", process=3, cmd="printf p; cat"); vm.io(3, max_bytes=0, wait_ms=5000)
    t = vm.template(); b = t.box(); t.close() # the VM has its own descriptors
    def basis(): r = b.ok("rewind"); assert r["elapsed_us"] > 0; eq(b.sh("cat f; md5sum -c sum; ls"), "t\nbig: OK\nbig\nf\nsum\n"); eq(b.io(3)["stdout"], b"p")
    for i in range(3): b.sh("echo x > f; rm big; echo n > new; sync"); b.ok("process_close", process=3); basis()
    b.sh("echo m > f"); b.ok("mark"); b.sh("echo x > f"); b.ok("rewind"); eq(b.sh("cat f"), "m\n") # an explicit mark comes first
    b.ok("mark", name="other"); eq(b.ok("trial", language="exec", cmd="cat f; echo y > f", to_mark=True)["stdout"], "m\n"); b.ok("unmark"); eq(b("trial", language="exec", cmd="true", to_mark=True)["ok"], False); basis() # and unmark uncovers the template
    with b.template() as u, u.box() as c: c.sh("echo c > f"); c.ok("rewind"); eq(c.sh("cat f"), "t\n")
    try:
        b.sh("echo s > f"); b.ok("snapshot", name=name); basis(); eq(b("restore", name="nope")["ok"], False); basis(); b.ok("restore", name=name); b.sh("echo x > f"); b.ok("rewind"); eq(b.sh("cat f"), "s\n") # from here on it is the snapshot
        eq(b.ok("info")["start"], "template"); b.ok("rewind", name="other"); eq(b.sh("cat f"), "m\n"); b.ok("rewind"); eq(b.sh("cat f"), "s\n")
    finally: vm("delete", name=name); b.__exit__(None)


@test()
def the_source_goes_on(vm):
    ino = lambda: vm.sh("ls -i | md5sum; cat /tmp/n f 2>/dev/null; cut -d' ' -f1 /proc/uptime").split("\n")
    vm.sh("echo 1 > /tmp/n; echo f > f"); a = ino(); ts = [vm.template() for _ in range(6)]; b = ino(); eq(a[:3], b[:3]); assert float(b[3]) >= float(a[3])
    eq(vm.ok("info")["disk_files"] <= 3, True); [t.close() for t in ts[1:]]
    with ts[0].box() as x: eq(x.sh("cat f"), "f\n")
    ts[0].close()


@test()
def refused_template_requests(vm):
    eq(vm("template", name="x")["error"], "a template has no name"); vm.silent()
    got = 0 # the controller does not receive: the VM must not wait for it
    for _ in range(200):
        t0 = time.monotonic(); r = vm("template"); assert time.monotonic() - t0 < 5
        if not r["ok"]: break
        got += 1
    eq(r, {"ok": False, "error": "the template socket is full, receive the earlier ones first"}) if got < 200 else None
    vm.sh("echo alive > f")
    for _ in range(got): [os.close(fd) for fd in vm.recv()]
    vm.silent()
    with vm.template() as t, t.box() as b: eq(b.sh("cat f"), "alive\n")
    vm.sock.close(); vm.sock = None
    for _ in range(2): eq(vm("template"), {"ok": False, "error": "the template socket is closed"})
    vm.sh("test -e f"); vm.ok("mark"); vm.ok("rewind")


@alone
def only_with_a_socket_and_checkpoints():
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); s, _s = socket.socketpair(); r, w = os.pipe(); f = os.open(BB, os.O_RDONLY); u = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); i = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); i.connect(("127.0.0.1", 9))
    give = (b.fileno(), s.fileno(), r, w, f, u.fileno(), i.fileno())
    def start(value, *args): return subprocess.run([BB, *args], input=b'{"op":"info"}\n{"op":"template"}\n', capture_output=True, env={**os.environ, **({"BLOODBOX_TEMPLATE_CHAN_FD": str(value)} if value is not None else {})}, pass_fds=give, timeout=20)
    for bad in ("", "x", "-1", "0", "2", "9999", "99999999999999999999", f" {b.fileno()}", f"{b.fileno()} ", f"{b.fileno()},", f"+{b.fileno()}", s.fileno(), r, w, f, u.fileno(), i.fileno()):
        x = start(bad, "serve", "--checkpoints", "alpine"); eq((bad, x.returncode, x.stdout), (bad, 125, b"")); assert b"BLOODBOX_TEMPLATE_CHAN_FD" in x.stderr, x.stderr
    for args in (("serve", "alpine"), ("run", "alpine", "true")): x = start(b.fileno(), *args); eq((x.returncode, x.stdout), (125, b"")); assert b"needs serve --checkpoints" in x.stderr
    for args, trial in ((("serve", "alpine"), False), (("serve", "--checkpoints", "alpine"), True), (("serve", "--snapshot", "alpine"), False)): # and without it everything is as before
        x = start(None, *args); info, no = map(json.loads, x.stdout.splitlines()); eq((x.returncode, info["templates"], info["trial"], info["state"], no["ok"]), (0, False, trial, "ready", False)); assert "BLOODBOX_TEMPLATE_CHAN_FD" in no["error"]
    x = start(b.fileno(), "serve", "--checkpoints", "alpine"); info, yes = map(json.loads, x.stdout.splitlines()); eq((info["templates"], yes["ok"]), (True, True))
    for z in (a, b, s, _s, u, i): z.close()
    for z in (r, w, f): os.close(z)


@alone
def wrong_descriptors_do_not_start():
    with Box("alpine") as vm, Box("ubuntu") as other:
        vm.sh("echo a > f"); t, t2, o = vm.template(), vm.template(), other.template(); a, b, c = t.fds, t2.fds, o.fds; n = len(a); eq(n, 4)
        w = os.open(TOP / f"build/tmp/w{os.getpid()}", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600); os.unlink(TOP / f"build/tmp/w{os.getpid()}"); r, _w = os.pipe(); d = os.open(TOP, os.O_RDONLY); z = os.open("/dev/zero", os.O_RDONLY)
        def start(fds, *opts, cmd="serve", image="alpine", text=None, close=False):
            args = [BB, cmd, *opts, "--from-template", text if text is not None else ",".join(map(str, fds)), image] + (["true"] if cmd == "run" else [])
            return subprocess.run(args, input=b'{"op":"exec","cmd":"cat f"}\n', capture_output=True, pass_fds=[] if close else fds, timeout=20)
        x = start(a); eq((x.returncode, json.loads(x.stdout)["stdout"]), (0, "a\n"))
        bad = [a[:3], a[:2], a[:1], [], a[::-1], [a[1], a[0]] + a[2:], a[:2] + [a[3], a[2]], b[:1] + a[1:], a[:1] + b[1:], a[:3] + b[3:], a[:2] + c[2:], a + [b[3]], a[:3] + [a[2]], a[:3] + [w], [r] + a[1:], a[:2] + [d] + a[3:], a[:3] + [z], a + b, a[:1] * 4]
        for fds in bad: x = start(fds); eq((fds, x.returncode, x.stdout), (fds, 125, b"")); assert b"--from-template" in x.stderr, x.stderr
        for text in ("", ",", "a", "0,1,2,3", f"{a[0]},,{a[1]},{a[2]}", ",".join(map(str, a)) + ",", " ".join(map(str, a)), f"-{a[0]},{a[1]},{a[2]}", ",".join(map(str, a)) + "x", "99999,99998,99997"):
            x = start(a, text=text); eq((text, x.returncode, x.stdout), (text, 125, b""))
        eq(start(a, close=True).returncode, 125) # announced but not inherited
        for opts in (("--mem", "256"), ("--cpus", "1"), ("--snapshot",), ("--from", "x"), ("--disk", "x"), ("--console",)): x = start(a, *opts); eq((opts, x.returncode, x.stdout), (opts, 125, b""))
        eq(start(a, "--from-template", "3,4,5").returncode, 2); x = start(a, cmd="run"); eq((x.returncode, x.stdout), (125, b"")); assert not (TOP / "x").exists()
        cut = os.open(TOP / f"build/tmp/c{os.getpid()}", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600); os.write(cut, os.pread(a[0], 10**8, 0)[:-1]); ro = os.open(TOP / f"build/tmp/c{os.getpid()}", os.O_RDONLY); os.unlink(TOP / f"build/tmp/c{os.getpid()}") # a state file that lost its last byte
        eq(start([ro] + a[1:]).returncode, 125); [os.close(q) for q in (w, r, _w, d, z, cut, ro)]
        eq(json.loads(start(a, "--checkpoints").stdout)["stdout"], "a\n"); [q.close() for q in (t, t2, o)]


@test()
def files_can_come_later(vm):
    vm.sh("echo a > f"); early = Box(vm.image, "--from-template", "-"); time.sleep(.1); eq(early.p.poll(), None)
    with vm.template() as t: vm.sh("echo b > f"); socket.send_fds(early.sock, [b"T"], t.fds)
    r = early.ok("info"); eq((r["start"], r["cpus"], r["templates"]), ("template", vm.ok("info")["cpus"], True)); eq(early.sh("cat f"), "a\n"); early.sh("echo c > f"); early.ok("rewind"); eq(early.sh("cat f"), "a\n")
    with early.template() as u, u.box() as b: eq(b.sh("cat f"), "a\n")
    early.__exit__(None)


@alone
def later_files_are_checked_too():
    with Box("alpine") as vm, vm.template() as t, vm.template() as t2:
        a, b = t.fds, t2.fds; w = os.open(BB, os.O_RDONLY)
        for tag, fds in ((b"T", a[:3]), (b"T", a[:2]), (b"T", a[::-1]), (b"T", b[:1] + a[1:]), (b"T", a[:3] + [w]), (b"T", a + [w]), (b"T", []), (b"X", a)):
            x = Box("alpine", "--from-template", "-", err=subprocess.PIPE); socket.send_fds(x.sock, [tag], fds); out, err = x.p.communicate(timeout=20); x.sock.close()
            eq((tag, fds, x.p.returncode, out), (tag, fds, 125, b"")); assert b"--from-template" in err, err
        os.close(w)
    for opts, socket_fd, code in (((), False, 125), (("--mem", "256"), True, 125), (("--snapshot",), True, 125), (("--from-template", "3,4,5"), True, 2), (("--from-template", "-"), True, 2)):
        x = Box("alpine", *opts, "--from-template", "-", socket_fd=socket_fd, err=subprocess.PIPE); eq((opts, x.p.communicate(timeout=20)[0], x.p.returncode), (opts, b"", code)); x.sock and x.sock.close()


@alone
def a_waiting_branch_ends_with_its_controller():
    children = lambda pid: subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    def gone(pids):
        end = time.monotonic() + 3
        while any(subprocess.run(["ps", "-p", p], capture_output=True).returncode == 0 for p in pids) and time.monotonic() < end: time.sleep(.01)
        eq([p for p in pids if subprocess.run(["ps", "-p", p], capture_output=True).returncode == 0], [])
    def wait(pid):
        end = time.monotonic() + 5
        while not children(pid) and time.monotonic() < end: time.sleep(.01)
        eq(len(children(pid)), 1); return children(pid)
    for how in ("stdin", "socket"):
        x = Box("alpine", "--from-template", "-"); helper = wait(x.p.pid); (x.p.stdin if how == "stdin" else x.sock).close(); eq((how, x.p.wait(3)), (how, 0)); gone(helper); x.p.stdin.close(); x.p.stdout.close(); x.sock.close()
    x = Box("alpine", "--from-template", "-"); helper = wait(x.p.pid); x.p.kill(); x.p.wait(); gone(helper); x.p.stdin.close(); x.p.stdout.close(); x.sock.close()
    code = f"import socket, subprocess, time\na, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)\np = subprocess.Popen([{BB!r}, 'serve', '--checkpoints', '--from-template', '-', 'alpine'], stdin=-1, stdout=-1, env={{'BLOODBOX_TEMPLATE_CHAN_FD': str(b.fileno())}}, pass_fds=[b.fileno()])\nb.close(); print(p.pid, flush=True); time.sleep(100)"
    owner = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True); pid = owner.stdout.readline().strip(); helper = wait(pid); owner.kill(); owner.wait(); owner.stdout.close(); gone([pid, *helper])


@alone
def the_saved_sandbox_is_as_good_as_a_new_one():
    import ctypes, tempfile; lib = ctypes.CDLL("/usr/lib/libsandbox.1.dylib")
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        home, f = pathlib.Path(d), pathlib.Path(d) / "sandbox"
        for n in ("Image", "initramfs.cpio", "images", "snapshots"): (home / n).symlink_to(TOP / "build" / n)
        def locked():
            with Box("alpine", home=home) as x:
                x.sh("true")
                for op in (b"file-read-data", b"file-read-metadata", b"file-write-create", b"network-outbound", b"process-fork", b"process-exec*", b"mach-lookup"): assert lib.sandbox_check(x.p.pid, op, 0) != 0, op
                eq(lib.sandbox_check(x.p.pid, b"sysctl-read", 0), 0)
        locked(); good, was = f.read_bytes(), f.stat(); eq(was.st_mode & 0o777, 0o600); assert 96 < len(good) < 5000
        locked(); eq((f.read_bytes(), f.stat().st_ino), (good, was.st_ino)) # used, not made again
        for bad in (b"", good[:50], good[:96], good[:-1], good + b"x", b"26A1" + good[4:], good[:30] + b"x" + good[31:], good[:96] + bytes(len(good) - 96), good[:96] + b"\xff" * (len(good) - 96)):
            f.unlink(); f.write_bytes(bad); f.chmod(0o600); locked(); eq((bad[:8], len(bad), f.read_bytes()), (bad[:8], len(bad), good))
        f.chmod(0o666); locked(); eq((f.stat().st_mode & 0o777, f.read_bytes()), (0o600, good)) # others could have changed it
        f.rename(home / "x"); f.symlink_to(home / "x"); locked(); eq((f.is_symlink(), f.read_bytes()), (False, good))
        f.unlink(); f.mkdir(); locked(); eq(sorted(p.name for p in home.iterdir() if p.name.startswith("sandbox")), ["sandbox"]) # it cannot be saved, and nothing is left


@alone
def nothing_remains_after_a_crash():
    with Box("alpine", "--mem", "1024") as keep:
        for turn in range(12):
            vm = Box("alpine", "--mem", "1024"); vm.sh("head -c 150000000 /dev/urandom > /tmp/x; head -c 30000000 /dev/urandom > y; sync"); vm.send("template"); time.sleep(turn * .008)
            vm.p.send_signal(signal.SIGKILL); vm.p.wait(); vm.p.stdin.close(); vm.p.stdout.close() # in the middle of it; all or nothing
            vm.sock.settimeout(1)
            try: t = Template("alpine", vm.recv())
            except (TimeoutError, ConnectionError): t = None
            vm.sock.close()
            if t:
                with t.box() as b: eq(b.sh("wc -c < /tmp/x; wc -c < y"), "150000000\n30000000\n")
                t.close()
        end = time.monotonic() + 5
        while subprocess.run(["pgrep", "-f", f"^{BB} serve --checkpoints --mem 1024"], capture_output=True).stdout.count(b"\n") > 2 and time.monotonic() < end: time.sleep(.05)
        eq([f for f in os.listdir(TOP / "build/tmp") if f.startswith("ck.")], []); keep.sh("true")
    dead = subprocess.Popen(["true"]); dead.wait(); old, live, odd = (TOP / "build/tmp" / n for n in (f"ck.{dead.pid}.0123abcd", f"ck.{os.getpid()}.0123abcd", f"ck.{dead.pid}.0123abcd.x")); [p.touch() for p in (old, live, odd)]
    with Box("alpine") as vm: vm.ok("mark") # clears what a SIGKILL at the worst moment would leave, and nothing else
    eq([p.exists() for p in (old, live, odd)], [False, True, True]); live.unlink(); odd.unlink()


@alone
def the_vmm_stays_locked():
    with Box("alpine") as vm, vm.template() as t, t.box() as b:
        lsof = lambda pid: subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-d", "3-999", "-Ftan"], capture_output=True, text=True).stdout
        for x in (vm, b):
            x.sh("true"); fds = x.p.args and lsof(x.p.pid); eq(fds.count("tunix"), 1) # only the line to its helper: the controller's socket is not within reach of the VMM
            import ctypes; lib = ctypes.CDLL("/usr/lib/libsandbox.1.dylib")
            for op in (b"file-read-data", b"file-write-create", b"network-outbound", b"process-fork", b"process-exec*", b"mach-lookup"): assert lib.sandbox_check(x.p.pid, op, 0) != 0, op
        b.sh("echo x > f; sync"); w = [l for l in lsof(b.p.pid).split("\n") if l.startswith("a")]; eq(sum(m in ("au", "aw") for m in w), 2) # its own block file and that line


@test()
def trials_leave_nothing(vm):
    vm.sh("echo old > f; echo t > /tmp/t; mkdir src"); vm.ok("process_start", process=5, cmd="printf keep; cat"); vm.io(5, max_bytes=0, wait_ms=5000)
    look = "find . /tmp -newermt 1970-01-01 -exec stat -c '%n %i %Y %Z %s' {} + 2>/dev/null | sort; cat f; dmesg 2>/dev/null | tail -1"; state = vm.sh(look)
    def trial(**kw): r = vm.ok("trial", language="exec", **kw); assert isinstance(r.pop("rewind_us"), int), r; return r
    same = dict(ok=True, code=0, stdout="", stderr="", timed_out=False, stdout_truncated=False, stderr_truncated=False)
    eq(trial(cmd="echo new > f; cat f; rm -rf src; echo x > /tmp/n; sync"), {**same, "stdout": "new\n"})
    eq(trial(argv=["sh", "-c", "cat; pwd; echo $A; exit 3"], stdin="AAEK", stdin_base64=True, base64=True, cwd="src", env={"A": "b c"}, to_mark=False), {**same, "code": 3, "stdout": base64.b64encode(b"\0\1\n/workspace/src\nb c\n").decode()})
    t = time.monotonic(); eq(trial(cmd="echo part; echo y > f; setsid sleep 100 & sleep 100", timeout_ms=150), {**same, "code": 124, "timed_out": True, "stdout": "part\n"}); assert time.monotonic() - t < 2
    eq(trial(argv=["/not/here"])["code"], 127); eq(trial(cmd="kill -9 -1; exit 6")["code"], 6) # which also kills the live process, for as long as the trial lasts
    r = trial(cmd="seq 1000; echo z > f", limit=10, capture="head_tail"); eq((r["stdout"], r["stdout_split"], r["stdout_total_bytes"]), ("1\n2\n3\n00\n"[:5] + "1000\n", 5, 3893))
    r = trial(argv=["cat"], stdin=base64.b64encode(ALL * 2000).decode(), stdin_base64=True, base64=True, limit=1 << 20); eq(base64.b64decode(r["stdout"]), ALL * 2000)
    r = vm("trial", language="exec", cmd="touch no", cwd="nope"); eq((r["ok"], r["errno"]), (False, 2)); assert r["rewind_us"] > 0
    eq(vm.sh(look), state); eq(vm("rewind")["error"], "no such mark"); eq(vm.io(5, wait_ms=5000)["stdout"], b"keep"); vm.ok("process_close", process=5)


@test()
def trials_from_a_mark(vm):
    eq(vm("trial", language="exec", cmd="touch no", to_mark=True)["error"], "to_mark needs a mark without a name"); vm.ok("mark", name="other"); eq(vm("trial", language="exec", cmd="touch no", to_mark=True)["ok"], False)
    vm.sh("test ! -e no; echo base > f"); vm.ok("mark"); vm.sh("echo later > f")
    eq(vm.ok("trial", language="exec", cmd="cat f; echo x > f", to_mark=False)["stdout"], "later\n"); eq(vm.sh("cat f"), "later\n") # its own point, not the mark
    eq(vm.ok("trial", language="exec", cmd="cat f; echo y > f; exit 2", to_mark=True)["stdout"], "later\n") # runs where the VM is, then goes to the mark
    for i in range(25): r = vm.ok("trial", language="exec", cmd=f"cat f; echo {i} >> f; cat f", to_mark=True); eq(r["stdout"], f"base\nbase\n{i}\n")
    eq(vm.sh("cat f"), "base\n"); vm.ok("rewind"); vm.ok("unmark"); eq(vm("trial", language="exec", cmd="true", to_mark=True)["ok"], False); vm.ok("rewind", name="other"); vm.sh("test ! -e f")
    for i in range(16 - 1): vm.ok("mark", name=f"m{i}")
    eq(vm("mark", name="more")["error"], "too many marks"); eq(vm.ok("trial", language="exec", cmd="echo 1")["stdout"], "1\n") # needs none of the places for marks


@test()
def refused_trials_run_nothing(vm):
    good = dict(language="exec", cmd="touch ran")
    for bad in (dict(language="python"), dict(language="shell"), dict(language=None), dict(language=1), dict(language="exec\0"), dict(to_mark=1), dict(to_mark="false"), dict(argv=["true"]), dict(cmd=5), dict(timeout_ms=0), dict(limit=-1), dict(capture="all"), dict(cwd="/etc"), dict(env=[]), dict(stdin=1), dict(stdin_base64=True), dict(base64="yes")):
        r = vm("trial", **{**good, **bad}); eq((bad, r["ok"], "rewind_us" in r, "code" in r), (bad, False, False, False))
    eq(vm("trial", cmd="touch ran")["ok"], False); vm.sh("test ! -e ran")


@alone
def trials_need_checkpoints():
    for opts in ([], ["--snapshot"]):
        p = subprocess.run([BB, "serve", *opts, "alpine"], input=b'{"op":"trial","language":"exec","cmd":"touch ran"}\n{"op":"exec","cmd":"ls"}\n', capture_output=True, timeout=20)
        a, b = map(json.loads, p.stdout.splitlines()); eq((a, b["stdout"]), ({"ok": False, "error": "start serve with --checkpoints to use this"}, ""))


def main():
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(TOP / "build/tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-1500:], time.time() - t
    # The crash test looks at the folder that all VMs use, so it runs by itself.
    for group in ([r for r in runs if r[0] != "nothing_remains_after_a_crash"], [r for r in runs if r[0] == "nothing_remains_after_a_crash"]):
        with cf.ThreadPoolExecutor(5) as ex:
            for (name, where, _), err, dt in ex.map(go, group):
                print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
                if err: print(err)
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests, {bad} failed"); sys.exit(bool(bad))


main()
