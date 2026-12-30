#!/usr/bin/env python3
"""TCP inside the guest against real VMs: python3 -I tests/test_loopback.py [TEST...]
On Alpine and Ubuntu, booted with one and with four virtual CPUs and started from the prepared snapshot; web servers in Python and Node on their images when these are there.
The servers are live processes of the unprivileged user: nc or a few lines of Perl accept, and a shell command has the connection as stdin and stdout."""
import array, base64, concurrent.futures as cf, hashlib, json, os, pathlib, random, socket, subprocess, sys, tempfile, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
HAVE = [i for i in ("python", "node") if (TOP / f"build/images/{i}.img").exists()]
STARTS = {"1": ("--cpus", "1"), "4": ("--cpus", "4"), "snapshot": ("--snapshot",)}
ALL, MAX = bytes(range(256)), (1 << 48) - 1
RUNS = []
PERL = """use Socket; socket(S, PF_INET, SOCK_STREAM, 0); setsockopt(S, SOL_SOCKET, SO_REUSEADDR, 1); bind(S, sockaddr_in($ARGV[0], INADDR_LOOPBACK)) or die "bind: $!"; listen(S, 64); $SIG{CHLD} = 'IGNORE';
while (1) { accept(C, S) or next; if (!fork) { $SIG{CHLD} = 'DEFAULT'; if ($ARGV[1] =~ /^RESET (.*)/) { syswrite(C, $1); select(undef, undef, undef, .1); setsockopt(C, SOL_SOCKET, SO_LINGER, pack('ii', 1, 0)); exit } open(STDIN, '<&C'); open(STDOUT, '>&C'); close(S); close(C); exec('/bin/sh', '-c', $ARGV[1]) } close(C) }"""
b64 = lambda b: base64.b64encode(b).decode()
sha = lambda b: hashlib.sha256(b).hexdigest()


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"
def timed(f): t = time.time(); r = f(); return r, time.time() - t


class Box:
    def __init__(self, image, *opts, fds=()):
        self.image, self.next = image, 0; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()])
        end.close(); self.dog = threading.Timer(90, self.p.kill); self.dog.start()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def no(self, op, errno=None, **kw): r = self(op, **kw); assert not r["ok"] and "error" in r and "code" not in r and r.get("errno") == errno, (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0): r = self.ok("exec", cmd=cmd); eq((r["code"], cmd), (code, cmd)); return r["stdout"]

    def listen(self, port, handler, wait=True):
        self.next += 1; self.ok("process_start", process=self.next, argv=["nc", "-lk", "-p", str(port), "-s", "127.0.0.1", "-e", "sh", "-c", handler] if self.image == "alpine" else ["perl", "-e", PERL, str(port), handler])
        if wait: eq(self.ok("wait_port", port=port), {"ok": True, "code": 0, "timed_out": False})
        return self.next
    def data(self, r, sent):
        r["stdout"] = base64.b64decode(r["stdout"], validate=True); eq((len(r["stdout"]), r["stderr"]), (r["stdout_bytes"], "")); assert 0 <= r["input_bytes"] <= sent; return r
    def tcp(self, port, data=b"", limit=262144, op="ok", **kw):
        r = self.data((self if op == "any" else self.ok)("tcp", port=port, stdin=b64(data), stdin_base64=True, base64=True, limit=limit, **kw), len(data)); assert r["stdout_bytes"] <= limit
        if r["ok"]: eq(set(r), {"ok", "code", "timed_out", "input_bytes", "stdout", "stdout_bytes", "stderr", "stdout_truncated"}); eq(r["timed_out"], r["code"] == 124)
        return r
    def io(self, id, data=b"", limit=262144, **kw):
        r = self.data(self.ok("stream", connection=id, base64=True, limit=limit, **({"stdin": b64(data), "stdin_base64": True} if data else {}), **kw), len(data)); eq((r["code"], r["running"], r["timed_out"], r["stdout_bytes"] <= limit), (0, True, False, True))
        eq(set(r), {"ok", "code", "running", "timed_out", "input_bytes", "stdout", "stdout_bytes", "stderr", "read_eof", "write_closed"}); return r
    def dial(self, id, port): eq(self.ok("connect", connection=id, port=port), {"ok": True, "code": 0, "timed_out": False, "running": True}); return id
    def get(self, id, n, limit=262144):
        """Exactly n bytes, or with None all until the end."""
        out, end = b"", time.time() + 20
        while n is None or len(out) < n: r = self.io(id, wait_ms=2000, limit=limit if n is None else min(limit, n - len(out))); out += r["stdout"]; assert time.time() < end, out[-99:]; \
            (n is None or len(out) == n or not r["read_eof"]) or eq(len(out), n); n = len(out) if n is None and r["read_eof"] else n
        return out
    def put(self, id, data):
        n = 0
        while n < len(data): n += self.io(id, data[n:n + 262144], wait_ms=5000, receive=False)["input_bytes"]
    def list(self): return {c["connection"]: (c["port"], c["sent"], c["received"], c["read_eof"], c["write_closed"]) for c in self.ok("connections")["connections"]}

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
def nobody_listens(vm):
    eq((vm.ok("info")["loopback"], vm.ok("connections")), (True, {"ok": True, "code": 0, "connections": []}))
    for op, kw, more in (("wait_port", {}, {}), ("connect", {"connection": 9}, {"running": False})): r, t = timed(lambda: vm.ok(op, port=7000, timeout_ms=150, **kw)); eq(r, {"ok": True, "code": 124, "timed_out": True, **more}); assert .14 < t < .4, t
    r, t = timed(lambda: vm.tcp(7000, b"x", timeout_ms=150)); eq((r["code"], r["input_bytes"], r["stdout"]), (124, 0, b"")); assert .14 < t < .4, t
    r, t = timed(lambda: vm.ok("wait_port", port=7000, timeout_ms=1)); assert r["timed_out"] and t < .1; eq(vm.list(), {})
    # Ports from which outgoing connections get their own: one that looks for itself must not find itself, and must not be in the way of the server that comes.
    for port in (32768, 40001, 46883, 46884, 50000, 60999, 65535, 1024): eq(vm.ok("wait_port", port=port, timeout_ms=60)["timed_out"], True)
    for port in (32768, 46884, 60999, 65535): vm.listen(port, "cat"); eq(vm.tcp(port, b"%d" % port)["stdout"], b"%d" % port)
    vm.sh("exec 2>&1; ! awk '$2 == $3' /proc/net/tcp | grep .")
    # One that starts later is noticed soon.
    vm.ok("process_start", process=77, cmd="sleep .4; exec " + ("nc -lk -p 7001 -e cat" if vm.image == "alpine" else "perl -e \"$P\" 7001 cat"), env={"P": PERL}); r, t = timed(lambda: vm.tcp(7001, b"late")); eq(r["stdout"], b"late"); assert .3 < t < 1, t


@test
def one_exchange(vm):
    big = random.Random(3).randbytes(1 << 20); vm.ok("write", path="big", content=b64(big), encoding="base64"); vm.ok("write", path="part", content=b64(big[:70000]), encoding="base64")
    vm.listen(7001, "cat"); vm.listen(7002, "cat part"); vm.listen(7003, "sha256sum"); vm.listen(7004, "printf part; sleep 1000"); vm.listen(7005, "echo no"); vm.listen(7006, "exec sleep 1000")
    for data in (b"", b"x", ALL * 512, big[:262144]): r = vm.tcp(7001, data); eq((r["code"], r["input_bytes"], r["stdout"] == data, r["stdout_truncated"]), (0, len(data), True, False))
    r = vm.tcp(7001, big); eq((r["stdout"] == big[:262144], r["stdout_truncated"]), (True, True)); r = vm.tcp(7003, big); eq((r["stdout"].split()[0].decode(), r["input_bytes"]), (sha(big), 1 << 20))
    for limit, cut in ((70000, False), (69999, True), (1, True), (70001, False)): r = vm.tcp(7002, limit=limit); eq((r["stdout"] == big[:min(limit, 70000)], r["stdout_truncated"], r["code"]), (True, cut, 0))
    r, t = timed(lambda: vm.tcp(7004, b"abc", timeout_ms=300)); eq((r["code"], r["timed_out"], r["stdout"], r["input_bytes"], r["stdout_truncated"]), (124, True, b"part", 3, False)); assert .29 < t < .6, t
    r = vm.tcp(7006, big, timeout_ms=200); eq((r["code"], r["stdout"]), (124, b"")); assert r["input_bytes"] > 0, r # taken by the kernel, not by the server
    # It answers and closes without reading: an error, since something got lost, but with the answer.
    for _ in range(20): r = vm.tcp(7005, big, op="any"); eq((r["ok"], r["stdout"]), (False, b"no\n")); assert r["errno"] in (32, 104), r
    r = vm.ok("tcp", port=7001, stdin="é☃", id="t"); eq((r["id"], r["stdout"], "lossy" in r), ("t", "é☃", False)); r = vm.ok("tcp", port=7001, stdin=b64(b"\xff"), stdin_base64=True); eq((r["stdout"], r["lossy"], r["stdout_bytes"]), ("\ufffd", True, 1)); eq(vm.list(), {})


@test
def streams(vm):
    big = random.Random(4).randbytes(900_001); vm.listen(7001, "cat"); vm.listen(7002, "sha256sum"); vm.listen(7003, "while [ ! -e go ]; do sleep .02; done; wc -c"); a = vm.dial(1, 7001)
    r, t = timed(lambda: vm.io(a, wait_ms=200)); eq((r["stdout"], r["read_eof"]), (b"", False)); assert .19 < t < .5, t; r, t = timed(lambda: vm.io(a, wait_ms=0)); assert t < .1
    r, t = timed(lambda: vm.io(a, ALL, wait_ms=5000)); assert t < .5; got = r["stdout"]; eq(got + vm.get(a, 256 - len(got)), ALL); vm.put(a, b"abcdef"); time.sleep(.05); eq([vm.io(a, limit=n, wait_ms=1000)["stdout"] for n in (1, 2, 100)], [b"a", b"bc", b"def"])
    r = vm.io(a, b"xy", receive=False, wait_ms=5000); eq((r["stdout"], r["input_bytes"]), (b"", 2)); eq(vm.get(a, 2), b"xy"); eq(vm.list(), {1: (7001, 264, 264, False, False)})
    # Both directions at once, in pieces of any size.
    n, out = 0, []
    while n < len(big) or sum(map(len, out)) < len(big): r = vm.io(a, big[n:n + random.choice((1, 5000, 262144))], limit=random.choice((3000, 262144)), wait_ms=2000); n += r["input_bytes"]; out.append(r["stdout"])
    eq(sha(b"".join(out)), sha(big)); r = vm.io(a, b"last", shutdown=True, wait_ms=0); eq((r["write_closed"], r["input_bytes"]), (True, 4)); eq(r["stdout"] + (vm.get(a, None) if not r["read_eof"] else b""), b"last")
    for _ in range(3): r, t = timed(lambda: vm.io(a, wait_ms=5000, shutdown=True)); eq((r["read_eof"], r["write_closed"], r["stdout"]), (True, True, b"")); assert t < .2, t
    r = vm.no("stream", connection=1, stdin="x", errno=32); eq((r["running"], r["read_eof"], r["write_closed"], r["input_bytes"]), (True, True, True, 0)); eq(vm.list()[1], (7001, 264 + len(big) + 4, 264 + len(big) + 4, True, True))
    vm.dial(2, 7002); vm.put(2, big); r = vm.io(2, shutdown=True, receive=False); eq((r["stdout"], r["write_closed"], r["read_eof"]), (b"", True, False)); eq(vm.get(2, None).split()[0].decode(), sha(big))
    # Nobody reads: the prefix that fits is taken and no more, and every byte that was taken arrives.
    vm.dial(3, 7003); total = 0
    while (r := vm.io(3, big[:262144], wait_ms=30))["input_bytes"]: total += r["input_bytes"]; assert total < 64 << 20
    r = vm.io(3, b"never", shutdown=True, wait_ms=30); eq((r["input_bytes"], r["write_closed"]), (0, False)); vm.sh("touch go"); r = vm.io(3, b"never", shutdown=True, wait_ms=5000); eq((r["input_bytes"], r["write_closed"]), (5, True)); eq(int(r["stdout"] + (b"" if r["read_eof"] else vm.get(3, None))), total + 5)
    for i in (1, 2, 3): eq(vm.ok("disconnect", connection=i), {"ok": True, "code": 0, "running": False})
    eq(vm.list(), {})


@test
def the_table(vm):
    vm.listen(7001, "cat"); ids = [1, MAX] + random.sample(range(2, MAX), 14)
    for i in ids: vm.dial(i, 7001)
    r = vm.no("connect", connection=77, port=7001, errno=24); eq(r["running"], False); r, t = timed(lambda: vm.no("connect", connection=ids[3], port=7999, errno=17)); eq(r["running"], True); assert t < .2; eq(set(vm.list()), set(ids))
    for i in ids: vm.put(i, b"%d" % i)
    for i in reversed(ids): eq(vm.get(i, len(b"%d" % i)), b"%d" % i)
    for i in ids[::2]: vm.ok("disconnect", connection=i); vm.no("stream", connection=i, stdin="x", errno=2)
    vm.ok("disconnect", connection=ids[0]); eq(set(vm.list()), set(ids[1::2])); vm.dial(77, 7001)
    for i in ids[1::2]: eq(vm.io(i, b"on", wait_ms=2000)["stdout"][:1], b"o")
    # They are the agent's: a command that kills everything of the user ends the servers and not the table, and nobody inherits a socket.
    eq(vm.sh("ls -l /proc/self/fd | grep -c socket", 1), "0\n"); vm.ok("exec", cmd="kill -9 -1"); time.sleep(.1); eq(len(vm.list()), 9)
    for i in ids[1::2]: vm.ok("disconnect", connection=i)
    vm.ok("disconnect", connection=77); eq(vm.list(), {}); eq(vm.sh("grep -c : /proc/net/tcp | sort -n | head -1 >/dev/null; awk '$4 == \"01\"' /proc/net/tcp"), "")


@test
def in_nobodys_way(vm):
    """A server can take the port that one of the agent's connections has got as its own, open or just closed."""
    vm.listen(7001, "cat"); vm.dial(1, 7001); eq(vm.tcp(7001, b"x")["stdout"], b"x"); rows = [x.split() for x in vm.sh("cat /proc/net/tcp").splitlines()[1:]]; own = {x[3]: int(x[1].split(":")[1], 16) for x in rows if x[2].endswith(":1B59")}
    for state in ("01", "06"): vm.listen(own[state], "echo server"); eq(vm.tcp(own[state])["stdout"], b"server\n")
    vm.put(1, b"still"); eq(vm.get(1, 5), b"still")


@test
def broken_connections(vm):
    s = vm.listen(7001, "echo hello; exec cat"); vm.dial(1, 7001); vm.dial(2, 7001); eq(vm.get(1, 6), b"hello\n"); time.sleep(.05); vm.ok("process_signal", process=s, action="kill"); vm.ok("process_close", process=s)
    eq((vm.get(2, None), vm.io(1, wait_ms=2000)["read_eof"]), (b"hello\n", True)) # what had arrived comes first
    vm.io(1, b"x"); time.sleep(.02)
    for _ in range(3): r = vm.no("stream", connection=1, stdin="x", errno=32); eq((r["running"], r["read_eof"]), (True, True)); eq(vm.io(1)["read_eof"], True)
    vm.listen(7002, "echo no"); vm.dial(3, 7002); r = vm.io(3, bytes(262144), wait_ms=300); got = r["stdout"] # closed with unread data
    for _ in range(20):
        r = vm("stream", connection=3, stdin="more", wait_ms=50); got += r["stdout"].encode()
        if not r["ok"]: break
    assert r["errno"] in (32, 104) and got == b"no\n", (r, got); eq([vm("stream", connection=3, stdin="x")["errno"] for _ in range(3)], [r["errno"]] * 3)
    if vm.image != "alpine":
        vm.listen(7003, "RESET partial"); vm.dial(4, 7003); time.sleep(.3); eq(vm.io(4, wait_ms=2000)["stdout"], b"partial") # a reset is no end, however often one asks
        for _ in range(3): eq(vm.no("stream", connection=4, wait_ms=2000, errno=104)["read_eof"], False)
        r = vm.tcp(7003, op="any"); eq((r["ok"], r["errno"], r["stdout"]), (False, 104, b"partial")); vm.ok("disconnect", connection=4)
    for i in (1, 2, 3): vm.ok("disconnect", connection=i)
    eq(vm.list(), {}); eq(vm.sh("echo alive"), "alive\n")


@test
def small_writes_do_not_wait(vm):
    vm.listen(7001, "while read -r x; do echo a; echo b; done"); vm.dial(1, 7001); start = time.time()
    for _ in range(50): vm.put(1, b"q"); vm.put(1, b"\n"); eq(vm.get(1, 4), b"a\nb\n")
    assert time.time() - start < .7, time.time() - start # 40 ms each otherwise


@test
def among_other_requests(vm):
    vm.ok("write", path="page", content="hello"); vm.listen(7001, "cat"); vm.dial(5, 7001); vm.put(5, b"kept"); vm.ok("shell", source="v=1"); vm.sh("true"); vm.ok("trim")
    vm.ok("term_open", argv=["cat"], wait_ms=0); w = {"port": 7001}
    for op, kw in (("wait_port", w), ("tcp", w), ("connect", {**w, "connection": 6}), ("stream", {"connection": 5}), ("disconnect", {"connection": 5}), ("connections", {})): r = vm.no(op, errno=16, **kw); assert "terminal" in r["error"], r
    vm.ok("term_close"); eq(vm.get(5, 4), b"kept"); eq(vm.list(), {5: (7001, 4, 4, False, False)})
    r = vm("run_steps", steps=[{"op": "exec", "cmd": "echo x > f; exit 3"}]); eq(r["rolled_back"], True); vm.ok("trial", language="exec", cmd="kill -9 -1"); eq(vm.io(5, b"on", wait_ms=2000)["stdout"], b"on") # both ends came back
    vm.listen(7002, "ls -l /proc/self/fd | grep -c socket; id -u; grep -c . page; test -n \"$(awk '$4 == \"01\"' /proc/net/tcp)\" && echo up"); eq(vm.tcp(7002)["stdout"].split()[1:], [b"1000", b"1", b"up"])
    r = vm("exec", cmd="nc -l -p 80 -w 1" if vm.image == "alpine" else "perl -MSocket -e 'socket(S, PF_INET, SOCK_STREAM, 0); bind(S, sockaddr_in(80, INADDR_LOOPBACK)) or exit 1'"); eq(r["code"], 1) # ports of the privileged stay theirs


@test
def nothing_is_reinterpreted(vm):
    vm.listen(7001, "echo x >> hits; cat"); time.sleep(.05); vm.sh("rm -f hits"); vm.dial(3, 7001); time.sleep(.05); p = {"port": 7001}; c = {"connection": 3}; n = {"connection": 4}
    for op, kws in {"wait_port": [{}, {"port": 0}, {"port": 65536}, {"port": "7001"}, {"port": -1}, {**p, "timeout_ms": 0}, {**p, "timeout_ms": 120001}, {**p, "host": "10.0.0.1"}, {**p, "address": "127.0.0.1"}, {**p, "stdin": "x"}, {**p, "limit": 5}, {**p, "wait_ms": 5}],
                    "tcp": [{}, {**p, "host": "example.com"}, {**p, "limit": 0}, {**p, "limit": 262145}, {**p, "timeout_ms": "5"}, {**p, "timeout_ms": 120001}, {**p, "stdin": 5}, {**p, "stdin_base64": True}, {**p, "stdin": "*", "stdin_base64": True}, {**p, "stdin": "x", "stdin_base64": 1}, {**p, "base64": 1}, {**p, "wait_ms": 5}, {**p, "connection": 3}, {**p, "shutdown": True}, {**p, "stdin": "x" * ((1 << 20) + 1)}],
                    "connect": [p, n, {**n, "port": 0}, {**n, "port": 65536}, {**p, "connection": 0}, {**p, "connection": -1}, {**p, "connection": MAX + 1}, {**p, "connection": "4"}, {**p, **n, "timeout_ms": 0}, {**p, **n, "stdin": "x"}, {**p, **n, "limit": 5}, {**p, **n, "wait_ms": 0}, {**p, **n, "host": "::1"}],
                    "stream": [{}, {"connection": 0}, {"connection": MAX + 1}, {**c, "port": 7001}, {**c, "stdin": "x", "limit": 0}, {**c, "stdin": "x", "limit": 262145}, {**c, "stdin": "x", "wait_ms": -1}, {**c, "stdin": "x", "wait_ms": 120001}, {**c, "stdin": "x", "timeout_ms": 5}, {**c, "stdin": "x", "shutdown": 1}, {**c, "stdin": "x", "receive": "no"}, {**c, "stdin": 1}, {**c, "stdin": "x", "base64": 0}, {**c, "stdin_base64": True}, {**c, "stdin": "x" * 262145}],
                    "disconnect": [{}, {"connection": 0}, {"connection": MAX + 1}, {**c, "port": 5}], "connections": [c, {"limit": 5}]}.items():
        for kw in kws: vm.no(op, **kw)
    eq(vm.list(), {3: (7001, 0, 0, False, False)}); eq(vm.sh("cat hits"), "x\n") # only the connection made above
    vm.no("stream", connection=4, errno=2); vm.no("trial", language="tcp", port=7001); r = vm("run_steps", steps=[{"op": "tcp", "port": 7001}]); assert not r["ok"] and "results" not in r


@test
def checkpoints_contain_it(vm):
    name = f"loop-{os.getpid()}-{random.getrandbits(40)}"; big = random.Random(5).randbytes(100_000); vm.ok("mark", name="before"); vm.listen(7001, "printf hello; cat; printf bye"); vm.listen(7002, "while [ ! -e go ]; do sleep .01; done; sha256sum")
    vm.dial(7, 7001); eq(vm.get(7, 2), b"he"); vm.dial(8, 7002); vm.put(8, big); vm.dial(9, 7001); vm.put(9, b"unread"); time.sleep(.05); vm.ok("mark"); vm.ok("mark", name="inner"); vm.ok("snapshot", name=name); fds = vm.template(); want = {7: (7001, 0, 2, False, False), 8: (7002, len(big), 0, False, False), 9: (7001, 6, 0, False, False)}
    def go_on(b, x):
        eq(b.list(), want); b.put(7, x); r = b.io(7, shutdown=True, receive=False); eq(r["write_closed"], True); eq(b.get(7, None), b"llo" + x + b"bye"); eq(b.get(9, 11), b"hellounread"); b.sh("touch go"); b.io(8, b"end", shutdown=True, receive=False); eq(b.get(8, None).split()[0].decode(), sha(big + b"end"))
        b.ok("disconnect", connection=8); b.dial(10, 7001); eq(b.get(10, 5), b"hello"); eq(b.tcp(7001, x)["stdout"], b"hello" + x + b"bye"); eq(set(b.list()), {7, 9, 10})
    try:
        boxes = [Box(vm.image, "--from", name), Box(vm.image, "--from", name), Box(vm.image, fds=fds), Box(vm.image, fds=fds)]
        try:
            for i, b in enumerate(boxes): go_on(b, b"branch%d" % i)
            for i, b in enumerate(boxes): b.ok("rewind"); go_on(b, b"again%d" % i)
        finally:
            for b in boxes: b.__exit__(None)
        go_on(vm, b"parent"); vm.ok("rewind", name="inner"); go_on(vm, b"inner"); vm.ok("rewind"); vm.ok("disconnect", connection=7); vm.ok("process_close", process=1); vm.ok("restore", name=name); go_on(vm, b"restored")
        vm.ok("rewind", name="before"); eq((vm.list(), vm.ok("processes")["processes"]), ({}, [])); vm.no("stream", connection=7, errno=2); vm.ok("rewind"); time.sleep(.5); go_on(vm, b"last")
    finally:
        for fd in fds: os.close(fd)
        vm.ok("delete", name=name)


@alone
def the_host_is_not_there():
    with socket.socket() as s, Box("alpine") as vm: # a listener on the Mac's own 127.0.0.1 that the guest must never find
        s.bind(("127.0.0.1", 0)); s.listen(); s.settimeout(.3); port = s.getsockname()[1]; eq(vm.ok("wait_port", port=port, timeout_ms=200)["timed_out"], True); eq(vm.tcp(port, b"x", timeout_ms=100)["code"], 124)
        vm.listen(port, "echo guest"); vm.dial(1, port); eq(vm.get(1, 6), b"guest\n"); eq(vm.tcp(port)["stdout"], b"guest\n")
        eq(subprocess.run(["/usr/sbin/lsof", "-a", "-n", "-P", "-p", str(vm.p.pid), "-i"], capture_output=True, text=True).stdout, "")
        try: s.accept(); raise AssertionError("connected")
        except TimeoutError: pass
        eq(vm.sh("ls /sys/class/net").split(), ["lo"])


@alone
def a_persistent_disk():
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        def session(*reqs): p = subprocess.run([BB, "serve", "--disk", f"{d}/disk", "alpine"], input="".join(json.dumps(r) + "\n" for r in reqs), capture_output=True, text=True, timeout=30); eq((p.returncode, p.stderr), (0, "")); return [json.loads(x) for x in p.stdout.splitlines()]
        r = session({"op": "process_start", "process": 1, "argv": ["nc", "-lk", "-p", "7001", "-e", "sh", "-c", "read -r x; echo $x > kept; echo $x"]}, {"op": "connect", "connection": 1, "port": 7001}, {"op": "stream", "connection": 1, "stdin": "saved\n", "wait_ms": 2000}); eq(r[2]["stdout"], "saved\n") # still open at the end
        eq(session({"op": "exec", "cmd": "cat kept"}, {"op": "connections"})[0]["stdout"], "saved\n")


@alone
def web_servers():
    node = "require('http').createServer((q, s) => { let b = ''; q.on('data', d => b += d); q.on('end', () => { s.write('got '); s.end(q.url + ' ' + b) }) }).listen(8000, '127.0.0.1')"
    for image in HAVE:
        for start in STARTS:
            with Box(image, *STARTS[start]) as vm:
                vm.ok("write", path="page", content="hello"); vm.ok("process_start", process=1, argv=["python3", "-m", "http.server", "8000", "--bind", "127.0.0.1"] if image == "python" else ["node", "-e", node]); eq(vm.ok("wait_port", port=8000, timeout_ms=20000)["timed_out"], False)
                ask = b"GET /page HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"; end = b"hello" if image == "python" else b"got /page "
                for _ in range(3): r = vm.tcp(8000, ask); assert r["code"] == 0 and r["stdout"].startswith(b"HTTP/1.") and b" 200 " in r["stdout"] and end in r["stdout"], r
                vm.dial(1, 8000); vm.put(1, ask[:20]); vm.ok("mark")
                for _ in range(2): vm.put(1, ask[20:]); assert end in vm.get(1, None); vm.ok("rewind")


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
