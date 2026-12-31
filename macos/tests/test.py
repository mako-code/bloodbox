#!/usr/bin/env python3
"""End-to-end tests against real VMs. Run with: python3 -I tests/test.py"""
import base64, concurrent.futures as cf, contextlib, gzip, hashlib, io, json, os, pathlib, signal, subprocess, sys, tarfile, threading, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
MODES = {"cold": [], "snapshot": ["--snapshot"]}
TESTS = []
def test(f): TESTS.append(f); return f

def run(image, script, *opts, **kw):
    return subprocess.run([BB, "run", *opts, image, script], capture_output=True, timeout=60, **kw)

class Serve:
    def __init__(self, image, *opts, env=None):
        self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    def raw(self, line):
        self.p.stdin.write(line + b"\n"); self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): return self.raw(json.dumps({"op": op, **kw}).encode())
    def sh(self, cmd, **kw): return self("exec", cmd=cmd, **kw)
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); self.rc = self.p.wait(20); self.err = self.p.stderr.read(); assert not rest, rest

def cpu_seconds(pid):
    m, s = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip().split(":")[-2:]; return int(m) * 60 + float(s)
def eq(a, b): assert a == b, f"{a!r:.500} != {b!r:.500}"
def full(out="", err="", code=0, **kw):
    return {"ok": True, "code": code, "stdout": out, "stderr": err, "timed_out": False, "stdout_truncated": False, "stderr_truncated": False, **kw}

@test
def run_streams_and_exit_code():
    for image, mark in (("alpine", b"ID=alpine"), ("ubuntu", b"ID=ubuntu")):
        for o in MODES.values():
            r = run(image, "cat /etc/os-release; uname -m; echo oops >&2; exit 7", *o)
            assert mark in r.stdout and b"aarch64" in r.stdout, r
            eq(r.stderr, b"oops\n"); eq(r.returncode, 7)
    eq(run("alpine", "kill -9 $$").returncode, 137)
    for m in ("64", "65", "1000", "8192"): eq(run("alpine", "echo ok", "--mem", m).stdout, b"ok\n")

@test
def exact_public_response():
    for image in ("alpine", "ubuntu"):
        for o in MODES.values():
            with Serve(image, *o) as s:
                s.p.stdin.write(b'{"op":"exec","cmd":"printf ready","timeout_ms":10000,"limit":16384}\n'); s.p.stdin.flush()
                eq(s.p.stdout.readline(), b'{"ok":true,"code":0,"stdout":"ready","stderr":"","timed_out":false,"stdout_truncated":false,"stderr_truncated":false}\n')
            eq(s.rc, 0)

@test
def unprivileged_and_isolated():
    for image in ("alpine", "ubuntu"):
        for o in MODES.values():
            with Serve(image, *o) as s:
                eq(s.sh("id -u; id -g; pwd")["stdout"], "1000\n1000\n/workspace\n")
                eq(s.sh("grep -E 'CapEff|CapBnd|NoNewPrivs' /proc/self/status | tr -s '\\t0' ' 0'")["stdout"].split(), ["CapEff:", "0", "CapBnd:", "0", "NoNewPrivs:", "1"])
                eq(s.sh("ls /sys/class/net")["stdout"], "lo\n")
                assert s.sh("cat /proc/filesystems | grep -E '9p|virtiofs|fuse|nfs'")["code"] == 1
                for bad in ("cat /dev/vda", "echo x > /dev/vport0p1", "echo x > /etc/passwd", "mount -t tmpfs x /tmp", "dmesg >/proc/sysrq-trigger", "ls /root", "kill -9 1 2>&1; cat /proc/1/mem"):
                    r = s.sh(bad); assert r["ok"] and r["code"] != 0, (bad, r)
                # no setuid path to root: the filesystem is nosuid and the tools honour no_new_privs
                assert s.sh("su root -c id </dev/null")["code"] != 0

@test
def files_roundtrip():
    with Serve("alpine", "--snapshot") as s:
        text = 'héllo "wörld" \\ \U0001f642\n\ttab\x01\x7f\n'
        eq(s("write", path="a/b/c.txt", content=text)["ok"], True)
        r = s("read", path="a/b/c.txt"); eq(r["content"], text); eq(r["size"], len(text.encode())); eq(r["truncated"], False)
        eq(s.sh("stat -c '%u %g %a' a/b/c.txt a/b")["stdout"], "1000 1000 644\n1000 1000 755\n")
        eq(s("edit", path="a/b/c.txt", old='"wörld"', new="$&\\1")["replacements"], 1)
        eq(s("read", path="a/b/c.txt")["content"], text.replace('"wörld"', "$&\\1"))
        s("write", path="d", content="x-x-x")
        r = s("edit", path="d", old="x", new="yy"); eq((r["ok"], r["matches"]), (False, 3)); eq(s("read", path="d")["content"], "x-x-x")
        eq(s("edit", path="d", old="x", new="yy", all=True)["replacements"], 3); eq(s("read", path="d")["content"], "yy-yy-yy")
        eq(s("edit", path="d", old="yy-", new="", all=True)["replacements"], 2); eq(s("read", path="d")["content"], "yy")
        eq(s("edit", path="d", old="nope", new="")["error"], "old text not found")
        blob = os.urandom(3 << 20)
        eq(s("write", path="blob", content=base64.b64encode(blob).decode(), encoding="base64")["bytes"], len(blob))
        r = s("read", path="blob", encoding="base64", limit=16 << 20); assert base64.b64decode(r["content"]) == blob
        import hashlib; eq(s.sh("sha256sum blob")["stdout"].split()[0], hashlib.sha256(blob).hexdigest())
        r = s("read", path="blob", encoding="base64", offset=1000, limit=10); eq(base64.b64decode(r["content"]), blob[1000:1010]); eq(r["truncated"], True)
        eq(s("read", path="blob", limit=64).get("lossy"), True)
        s("write", path="e", content=""); eq(s("read", path="e")["content"], "")
        s("write", path="e", content="1"); s("write", path="e", content="2", append=True); eq(s("read", path="e")["content"], "12")
        s.sh("chmod 755 e"); s("write", path="e", content="z"); eq(s.sh("stat -c %a e; cat e")["stdout"], "755\nz")

@test
def paths_cannot_escape():
    with Serve("alpine", "--snapshot") as s:
        s.sh("ln -s /etc etc; ln -s /etc/passwd pw; ln -s ../.. up; mkfifo fifo; mkdir dir; ln -s dir in; echo hi > dir/f; echo s > secret; chmod 000 secret")
        for p in ("/etc/passwd", "../etc/passwd", "etc/passwd", "pw", "up/etc/passwd", "a/../../etc/passwd", "fifo", "dir", ".", "", "x\0y", "secret", "missing"):
            for r in (s("read", path=p), s("edit", path=p, old="r", new="s")): assert not r["ok"], (p, r)
            if p not in ("missing",):
                r = s("write", path=p, content="x"); assert not r["ok"], (p, r)
        for p in ("etc/new/x", "../q/x"): assert not s("write", path=p, content="x")["ok"]
        eq(s.sh("ls -d /etc/new /q")["stdout"], "")
        eq(s("read", path="in/f")["content"], "hi\n"); eq(s("read", path="dir/../dir/./f")["content"], "hi\n")

@test
def limits_and_timeouts():
    with Serve("ubuntu", "--snapshot") as s:
        r = s.sh("head -c 100000 /dev/zero | tr '\\0' a; printf bbbbb >&2", limit=5)
        eq(r, full("aaaaa", "bbbbb", stdout_truncated=True))
        eq(s.sh("printf 12345", limit=5), full("12345"))
        eq(s.sh("printf 1", limit=0), full("", stdout_truncated=True))
        t = time.time(); r = s.sh("echo part; sleep 30 & sleep 30", timeout_ms=200); dt = time.time() - t
        eq((r["ok"], r["timed_out"], r["code"], r["stdout"]), (True, True, 124, "part\n")); assert .19 < dt < .6, dt
        eq(s.sh("pgrep sleep | wc -l")["stdout"], "0\n")
        r = s.sh("yes | head -c 9000000", limit=8 << 20); eq(len(r["stdout"]), 8 << 20); eq(r["stdout_truncated"], True)
        eq(s.sh("cat")["stdout"], "") # stdin is empty
        eq(s.sh("printf '\\377ok'")["stdout"], "\ufffdok")

# Every way we know of to outlive a command. Each leaves a process appending to its own file.
ESCAPES = {
    "background": "{L} & sleep 0.1; echo started",
    "holds_stdout": "(while :; do echo x >> $F; echo noise; sleep 0.01; done) & sleep 0.1; echo started",
    "setsid": "setsid sh -c '{L}' >/dev/null 2>&1 & sleep 0.1; echo started",
    "daemon": "(setsid sh -c '({L}) & exit' </dev/null >/dev/null 2>&1 &); sleep 0.1; echo started",
    "ignores_signals": "sh -c 'trap \"\" TERM HUP INT QUIT; {L}' & sleep 0.1; echo started",
    "stopped": "setsid sh -c '{L}' & sleep 0.1; kill -STOP -1 2>/dev/null; echo started",
    "respawner": "r() { echo x >> $F; r & }; r; sleep 0.1; echo started",
}
def user_procs(s):
    return s("exec", argv=["sh", "-c", "n=0; for p in /proc/[0-9]*; do [ \"$(stat -c %u $p 2>/dev/null)\" = 1000 ] && n=$((n+1)); done; echo $n"])["stdout"]

@test
def nothing_outlives_a_command():
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--snapshot") as s:
            clean = user_procs(s)
            for name, script in ESCAPES.items():
                t = time.time()
                r = s.sh(script.replace("{L}", "while :; do echo x >> $F; sleep 0.01; done"), env={"F": f"/workspace/{name}"}, timeout_ms=3000)
                dt = time.time() - t; assert dt < 4, (name, dt)
                assert r["ok"] and ("started" in r["stdout"] or name in ("stopped", "respawner")), (name, r)
                n1 = s.sh(f"cat {name} 2>/dev/null | wc -c")["stdout"]; assert int(n1) > 0, f"{name} never ran"; time.sleep(.05)
                eq((name, s.sh(f"cat {name} 2>/dev/null | wc -c")["stdout"]), (name, n1))
                eq((name, user_procs(s)), (name, clean))
            # the same on timeout, including a detached session, and the bound covers the whole command
            t = time.time(); r = s.sh("echo part; (setsid sleep 77 &); trap '' TERM; sleep 88", timeout_ms=200); dt = time.time() - t
            eq((r["timed_out"], r["code"], r["stdout"]), (True, 124, "part\n")); assert .19 < dt < .6, dt
            eq(user_procs(s), clean); eq(s.sh("ps -ef | grep -c '[s]leep'")["stdout"], "0\n")

@test
def escapes_on_smp():
    with Serve("alpine", "--cpus", "4", "--mem", "512") as s:
        clean = user_procs(s)
        for _ in range(5):
            r = s.sh("r() { r & r & }; for i in 1 2 3 4; do r & done; sleep 0.1; echo x", timeout_ms=1000); assert r["ok"], r
            eq(user_procs(s), clean)
        eq(s.sh("echo alive")["stdout"], "alive\n")

@test
def exec_argv_env_cwd_stdin():
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--snapshot") as s:
            x = lambda *a, **k: s("exec", argv=list(a), **k)
            s("write", path="subdir/f", content="data\n")
            r = s.raw(b'{"op":"exec","argv":["cat"],"stdin":"AAE=","stdin_base64":true,"base64":true,"cwd":"subdir","env":{"VAR":"hello"}}')
            eq(r, full("AAE="))
            nasty = ["$HOME", "`id`", "a b", "", "'\"\\", "*", "; echo pwned", "h\u00e9\n", "-n"]
            eq(x("printf", "[%s]", *nasty)["stdout"], "".join(f"[{a}]" for a in nasty))
            eq(x("sh", "-c", 'echo "$VAR|$HOME|$USER|$PATH|$#"', "x", "1", "2", env={"VAR": "a=b $x", "HOME": "/tmp"})["stdout"],
               "a=b $x|/tmp|bloodbox|/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin|2\n")
            eq(s.sh("echo $VAR", env={"VAR": "cmd"})["stdout"], "cmd\n"); eq(s.sh("echo [$VAR]")["stdout"], "[]\n")
            eq(x("pwd", cwd="subdir")["stdout"], "/workspace/subdir\n"); eq(s.sh("cat f", cwd="./subdir")["stdout"], "data\n"); eq(x("pwd", cwd=".")["stdout"], "/workspace\n")
            s.sh("mkdir closed; chmod 0 closed; ln -s /etc out; ln -s subdir in")
            for bad in ("nope", "..", "subdir/../..", "out", "/etc", "subdir/f", "closed"): assert not x("pwd", cwd=bad)["ok"], bad
            eq(x("cat", "f", cwd="in")["stdout"], "data\n")
            s.sh("printf '#!/bin/sh\\necho script $1\\n' > tool; cp tool noexec; chmod 755 tool")
            eq(x("./tool", "z")["stdout"], "script z\n"); eq(x("tool", env={"PATH": "/nonexistent:/workspace:/bin:/usr/bin"})["stdout"], "script\n")
            eq(x("nope-cmd")["code"], 127); eq(x("./noexec")["code"], 126); eq(x("/workspace")["code"], 126)
            # stdin: text, larger than any pipe while output flows, ignored by the command, and absent
            eq(x("cat", stdin="h\u00e9 \x00\n")["stdout"], "h\u00e9 \x00\n")
            blob = os.urandom(6 << 20); r = x("cat", stdin=base64.b64encode(blob).decode(), stdin_base64=True, base64=True, limit=8 << 20)
            assert base64.b64decode(r["stdout"]) == blob
            t = time.time(); eq(x("true", stdin="x" * (4 << 20))["code"], 0); assert time.time() - t < 1
            r = x("sleep", "9", stdin="x" * (4 << 20), timeout_ms=100); eq(r["timed_out"], True)
            eq(x("cat")["stdout"], ""); eq(x("cat", stdin="")["stdout"], "")
            r = s.sh("printf '\\377\\000'; printf '\\376' >&2", base64=True); eq((r["stdout"], r["stderr"]), ("/wA=", "/g=="))
            eq(x("sh", "-c", "ls /proc/$$/fd; :", stdin="q")["stdout"].split(), ["0", "1", "2"]); eq(s.sh("ls /proc/$$/fd; :")["stdout"].split(), ["0", "1", "2"])
            eq(len(x("sh", "-c", 'echo $#', "x", *["a"] * 4000)["stdout"]), 5)
            for bad in ({}, {"cmd": "true", "argv": ["true"]}, {"argv": []}, {"argv": [""]}, {"argv": "true"}, {"argv": ["true", 1]}, {"argv": ["a\0b"]}, {"cmd": ["true"]}, {"cmd": "true", "env": ["A=1"]},
                        {"cmd": "true", "env": {"A": 1}}, {"cmd": "true", "env": {"A=B": "1"}}, {"cmd": "true", "env": {"": "1"}}, {"cmd": "true", "env": {"A": "x\0"}}, {"cmd": "true", "cwd": 1}, {"cmd": "true", "stdin": 1},
                        {"cmd": "true", "stdin_base64": True}, {"cmd": "true", "stdin": "%%%%", "stdin_base64": True}, {"cmd": "true", "base64": "yes"}, {"argv": ["true"] * 5000}):
                r = s("exec", **bad); assert r["ok"] is False and r["error"], (bad, r)
            eq(s.sh("echo fine")["stdout"], "fine\n")

@test
def idle_memory_is_returned():
    with Serve("alpine", "--snapshot") as s:
        eq(0, s.sh("head -c 5242880 /dev/urandom > r; md5sum r > sum; cp r /tmp/r; test $(wc -c < /tmp/r) = 5242880 || exit 1; dd if=/dev/zero of=z bs=1M count=300 2>/dev/null", timeout_ms=20000)["code"])
        full_, t = s("info")["host_footprint_bytes"], time.time()
        while time.time() - t < 12: # polling would keep the VM busy: look only every 5 s
            time.sleep(5); now = s("info")["host_footprint_bytes"]
            if now < full_ / 3: break
        assert now < full_ / 3, (full_ >> 20, now >> 20)
        eq(s.sh("md5sum -c sum; cmp r /tmp/r && echo same; wc -c < z")["stdout"], "r: OK\nsame\n314572800\n")

@test
def writes_and_edits_replace_files_atomically():
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--snapshot") as s:
            stat = lambda f, what: s.sh(f"stat -c '{what}' {f}")["stdout"].strip(); names = lambda: s.sh("ls -A")["stdout"].split()
            s("write", path="f", content="old"); a = stat("f", "%i"); eq(s("write", path="f", content="new")["ok"], True); b = stat("f", "%i"); assert a != b
            eq(s("edit", path="f", old="new", new="newer")["ok"], True); assert stat("f", "%i") != b; eq(s("read", path="f")["content"], "newer"); eq(names(), ["f"])
            # what a program sees of the file: mode, symbolic links, hard links, other people's directories
            s.sh("chmod 750 f; ln -s f l; mkdir d e; ln -s ../f d/l; ln -s d dd; ln h1 h2 2>/dev/null; echo h > h1; ln h1 h2; echo r > ro; chmod 444 ro; echo n > e/n; chmod 555 e; ln -s nowhere dangling")
            for link in ("l", "d/l", "dd/l"): eq(s("write", path=link, content=link)["ok"], True); eq(s("read", path="f")["content"], link)
            eq(stat("f l d/l", "%a %F"), "750 regular file\n777 symbolic link\n777 symbolic link")
            eq(s("write", path="h1", content="both")["ok"], True); eq(s("read", path="h2")["content"], "both"); eq(stat("h1", "%h"), "2")
            eq(s("write", path="ro", content="x")["errno"], 13); eq(s("read", path="ro")["content"], "r\n")
            eq(s("write", path="e/n", content="in place")["ok"], True); eq(s("read", path="e/n")["content"], "in place"); eq(s("write", path="e/new", content="")["errno"], 13)
            eq(s("write", path="dangling", content="made")["ok"], True); eq(s("read", path="nowhere")["content"], "made")
            for p, e in (("d", 21), ("new/", 21), ("f/x", 20), ("..", 18), ("n" * 256, 36)): eq((p, s("write", path=p, content="").get("errno")), (p, e))
            eq(s("write", path="n" * 255, content="long")["ok"], True); eq(s("edit", path="n" * 255, old="long", new="ok")["ok"], True)
            if image == "ubuntu": eq(s.sh("echo a > x; setfattr -n user.k -v v x 2>&1 || perl -e 'exit 0'")["ok"], True)
            assert not [n for n in names() if n.startswith(".bloodbox")]
    # a full disk: the old content survives, nothing is left behind and no space is lost
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--mem", "512") as s:
            old = "precious " * 40000; s("write", path="f", content=old); s("write", path="log", content="line\n" * 1000)
            s.sh("mkdir sub; i=0; while [ $i -lt 40 ]; do truncate -s 0 t; dd if=/dev/zero of=fill$i bs=1048576 count=1024 2>/dev/null || break; i=$((i+1)); done; dd if=/dev/zero of=fill bs=4096 2>/dev/null; sync", timeout_ms=60000)
            free = lambda: int(s.sh("df -k . | tail -1 | tr -s ' ' | cut -d' ' -f4")["stdout"]); assert free() < 64, free()
            for _ in range(5):
                eq(s("write", path="f", content="n" * 900000)["errno"], 28); eq(s("write", path="sub/new", content="n" * 900000)["errno"], 28)
                eq(s("edit", path="f", old="precious", new="x" * 30, all=True)["errno"], 28); eq(s("write", path="log", content="y" * 900000, append=True)["errno"], 28)
            assert s("read", path="f")["content"] == old; eq(s("read", path="log")["content"], "line\n" * 1000)
            eq(s.sh("ls -A sub; ls -A | grep bloodbox")["stdout"], ""); assert free() < 64; s.sh("rm fill*; sync"); eq(s("write", path="f", content="fits")["ok"], True); eq(s("read", path="f")["content"], "fits")

@test
def killed_writers_leave_old_or_new_files():
    # SIGKILL the VM at random moments while files are replaced; the next VM finds each file complete, old or new
    import random
    def one(seed):
        rng = random.Random(seed); path = str(TOP / f"build/tmp/atomic-{os.getpid()}-{seed}.img"); text = lambda f, v: f"{f} {v}\n" * 5000; done = {}
        try:
            for life in range(12):
                with Serve(("alpine", "ubuntu")[seed % 2], "--disk", path) as s:
                    for f, v in done.items():
                        got = s("read", path=f)["content"]; ok = [x for x in range(v, v + 2) if got == text(f, x)]; assert ok, (life, f, v, got[:60], len(got)); done[f] = ok[0]
                    eq(s.sh("ls -A | grep -c bloodbox")["stdout"], "0\n")
                    for f in ("a", "b", "c"):
                        if f not in done: s("write", path=f, content=text(f, 0)); done[f] = 0
                    s.sh("sync"); stop = time.time() + rng.random() * .15; synced = dict(done)
                    while time.time() < stop:
                        f = rng.choice("abc"); v = done[f] + 1; r = s("write", path=f, content=text(f, v)) if rng.random() < .5 else s("edit", path=f, old=f" {v - 1}\n", new=f" {v}\n", all=True); eq(r["ok"], True); done[f] = v
                        if rng.random() < .3: s.sh("sync"); synced = dict(done)
                    s.p.kill(); s.p.wait(); s.p.stdin.close(); s.p.stdin = open(os.devnull)
                # not everything since the last sync has to be there, but whatever is must be complete
                with Serve(("alpine", "ubuntu")[seed % 2], "--disk", path) as s:
                    for f in done:
                        got = s("read", path=f)["content"]; ok = [x for x in range(synced[f], done[f] + 1) if got == text(f, x)]; assert ok, (life, f, synced[f], done[f], got[:60], len(got)); done[f] = ok[0]
        finally: pathlib.Path(path).unlink(missing_ok=True)
    with cf.ThreadPoolExecutor(4) as ex: list(ex.map(one, range(4)))

@test
def disk_overlay_is_consistent():
    # random unaligned writes, checked after dropping nothing and everything: the guest cache is far smaller than the file
    with Serve("alpine", "--mem", "96") as s:
        script = "dd if=/dev/urandom of=a bs=1M count=200 2>/dev/null; cp a b; for i in 1 2 3 4 5 6 7 8; do dd if=/dev/urandom of=p bs=3333 count=1 2>/dev/null; dd if=p of=a bs=3333 seek=$((i*7919)) conv=notrunc 2>/dev/null; dd if=p of=b bs=3333 seek=$((i*7919)) conv=notrunc 2>/dev/null; done; sync; cmp a b && echo same; find / -xdev -type f 2>/dev/null | grep -v workspace | xargs md5sum 2>/dev/null | md5sum"
        one = s.sh(script, timeout_ms=40000)["stdout"]; assert one.startswith("same\n"), one
        eq(s.sh(script.split("sync; ")[1].split("; ", 1)[1], timeout_ms=40000)["stdout"], one[5:])

CK = TOP / "build/checkpoints"
def tree(s): return s.sh("ls /tmp; cat * 2>/dev/null | md5sum; ls | tr '\\n' ' '")["stdout"]

@test
def marks_roll_back_everything():
    for image, o in (("alpine", []), ("ubuntu", ["--snapshot"]), ("alpine", ["--cpus", "4", "--mem", "512"])):
        with Serve(image, "--checkpoints", *o) as s:
            s.sh("echo 1 > a; echo t > /tmp/t; head -c 31457280 /dev/urandom > big; sync"); eq(s.sh("wc -c < big")["stdout"].strip(), "31457280")
            base = tree(s); eq(s("mark")["ok"], True); eq(s("mark")["ok"], False)
            for n in range(3): # one mark serves any number of rewinds
                eq(tree(s), base)
                s.sh(f"echo {n} >> a; rm big /tmp/t; dd if=/dev/zero of=new bs=1M count=50 2>/dev/null; echo x > /tmp/u; sync"); assert tree(s) != base
                r = s("rewind"); assert r.pop("elapsed_us") > 0; eq(r, {"ok": True})
            s("write", path="a", content="second"); two = tree(s); eq(s("mark", name="two")["ok"], True)
            eq(s("rewind")["ok"], True); eq(tree(s), base); eq(s("rewind", name="two")["ok"], True); eq(tree(s), two)
            eq(s("unmark")["ok"], True); eq(s("rewind")["ok"], False); eq(tree(s), two); eq(s("rewind", name="two")["ok"], True); eq(tree(s), two)
            t = time.time(); eq(s.sh("sleep 0.2; date +%s")["code"], 0); assert .19 < time.time() - t < .5
            assert abs(int(s.sh("date +%s")["stdout"]) - time.time()) < 3
            eq(s.sh("nproc")["stdout"], "4\n" if "--cpus" in o else "1\n")
            if "--cpus" in o: eq(s.sh("for i in 1 2 3 4; do (i=0; while [ $i -lt 20000 ]; do i=$((i+1)); done; echo d) & done; wait")["stdout"], "d\n" * 4)
        eq(s.rc, 0)

@test
def snapshots_stop_the_guest_before_reading_its_disk():
    # Memory and disk must be from one instant, or a guest writeback in between is lost (as in 0.3.0). Hold up the
    # helper that creates the files until well after the guest's next 5 s flush: the VM must not run meanwhile.
    name = f"stop{os.getpid()}"
    def one(image):
        with Serve(image, "--checkpoints", "--mem", "2048") as s:
            sums = s.sh("for i in 1 2 3 4 5 6 7 8 9; do head -c 20000000 /dev/urandom > w$i; done; md5sum w*")["stdout"]
            helper = int(subprocess.run(["pgrep", "-P", str(s.p.pid)], capture_output=True, text=True).stdout); os.kill(helper, signal.SIGSTOP)
            guard = threading.Timer(20, s.p.kill); guard.start()
            try:
                eq([s(op)["ok"] for op in ("mark", "rewind", "unmark")], [True] * 3) # marks need no help and no file operation
                s.p.stdin.write(json.dumps({"op": "snapshot", "name": name}).encode() + b"\n"); s.p.stdin.flush(); time.sleep(.2); a = cpu_seconds(s.p.pid); time.sleep(6); b = cpu_seconds(s.p.pid)
            finally: guard.cancel(); os.kill(helper, signal.SIGCONT)
            eq(json.loads(s.p.stdout.readline()), {"ok": True}); assert b - a < .02, f"guest ran for {b - a:.2f}s of CPU time"
            s.sh("rm w*; sync"); eq(s("restore", name=name)["ok"], True); eq(s("trim")["ok"], True); eq(s.sh("md5sum w*")["stdout"], sums); eq(s("delete", name=name)["ok"], True)
        eq(s.rc, 0)
    with cf.ThreadPoolExecutor(2) as ex: list(ex.map(one, ("alpine", "ubuntu")))

@test
def rewinds_get_fresh_entropy():
    with Serve("alpine", "--checkpoints", "--snapshot") as s:
        s("mark"); seen = set()
        for _ in range(8): seen.add(s.sh("head -c 16 /dev/urandom | od -An -tx1; cat /proc/sys/kernel/random/uuid")["stdout"]); s("rewind")
        eq(len(seen), 8)

@test
def snapshots_branch_independently():
    name = f"t{os.getpid()}"
    try:
        with Serve("ubuntu", "--checkpoints", "--snapshot") as s:
            s.sh("echo base > f; echo mem > /tmp/m; head -c 8388608 /dev/urandom > r"); base = tree(s)
            eq(s("snapshot", name=name), {"ok": True}); eq(s("snapshot", name=name)["error"], "snapshot exists, choose another name")
            s("write", path="f", content="source goes on")
            def branch(n):
                with Serve("ubuntu", "--from", name) as b:
                    eq(b("info")["start"], "checkpoint"); eq(tree(b), base)
                    b("write", path="f", content=f"branch {n}"); b.sh("sync"); time.sleep(.1); return b("read", path="f")["content"], b.sh("cat /tmp/m; cat /proc/sys/kernel/random/uuid")["stdout"]
            with cf.ThreadPoolExecutor(12) as ex: out = list(ex.map(branch, range(24)))
            eq([o[0] for o in out], [f"branch {n}" for n in range(24)]); eq(len({o[1] for o in out}), 24)
            eq(s("read", path="f")["content"], "source goes on"); eq(s("restore", name=name)["ok"], True); eq(tree(s), base)
            s.sh("rm -f r f"); eq(s("rewind")["ok"], True); eq(tree(s), base) # back to the restored snapshot
            # a branch can branch, and outlives the deletion of what it came from
            with Serve("ubuntu", "--checkpoints", "--from", name) as b:
                eq(b("ping")["ok"], True) # it has opened everything by now
                eq(s("delete", name=name)["ok"], True); eq(s("delete", name=name)["error"], "no such snapshot"); eq(tree(b), base)
                b("write", path="f", content="child"); eq(b("snapshot", name=name)["ok"], True)
            eq(run("ubuntu", "cat f", "--from", name).stdout, b"child")
            eq(subprocess.run([BB, "checkpoints", "ubuntu"], capture_output=True, text=True).stdout.split().count(name), 1)
            assert not s("restore", name="never")["ok"]; eq(s.sh("echo fine")["stdout"], "fine\n")
    finally: subprocess.run([BB, "delete", "ubuntu", name], capture_output=True)
    assert name not in os.listdir(CK / "ubuntu")

@test
def large_disks_branch_and_go_back():
    # More than 32 MiB of changed blocks are cloned instead of copied; each generation adds a file until they are merged
    pid = os.getpid(); names = []; change = "for i in 1 2 3 4 5; do dd if=/dev/urandom of=big bs=4096 count=3 seek=$((i * 1777 + {n} * 13)) conv=notrunc 2>/dev/null; done; echo {n} > n; md5sum big n > sum; sync"
    def ok(v, cmd): r = v.sh(cmd, timeout_ms=60000); eq((r["code"], r["stderr"]), (0, "")); return r["stdout"]
    def intact(v, n): eq(v("trim")["ok"], True); eq(ok(v, "md5sum -c sum >/dev/null && cat n"), f"{n}\n")
    live = [Serve("ubuntu", "--checkpoints", "--mem", "512")]
    try:
        v = live[0]; ok(v, "head -c 50331648 /dev/urandom > big; " + change.format(n=0)); files = []
        for g in range(1, 9): # each VM is a branch of the one before, which goes on writing and stays alive
            names.append(f"gen{pid}-{g}"); eq(v("snapshot", name=names[-1]), {"ok": True}); ok(v, change.format(n=100 + g))
            c = Serve("ubuntu", "--checkpoints", "--from", names[-1]); live.append(c); intact(c, g - 1); ok(c, change.format(n=g)); intact(v, 100 + g); files.append(c("info")["disk_files"]); v = c
        assert max(files) > 2 and max(files) <= 6, files
        for i, b in enumerate(live[:-1]): intact(b, 101 + i)
        # marks keep the blocks of every snapshot that was restored since, also after it is deleted
        eq(v("mark", name="top")["ok"], True)
        for i, name in enumerate(names): eq(v("restore", name=name)["ok"], True); intact(v, i); eq(v("mark", name=f"m{i}")["ok"], True); eq(v("delete", name=name)["ok"], True)
        for i in (3, 0, 7, 5): ok(v, change.format(n=50)); eq(v("rewind", name=f"m{i}")["ok"], True); intact(v, i)
        eq(v("rewind", name="top")["ok"], True); intact(v, 8)
        for m in ["top"] + [f"m{i}" for i in range(len(names))]: eq(v("unmark", name=m)["ok"], True)
        r = v("info"); assert r["disk_files"] <= 6 and r["disk_file_bytes"] < 400 << 20, r; intact(v, 8)
        # going back to one mark over and over neither keeps blocks nor lets the file grow
        eq(v("mark")["ok"], True); used = v("info")["disk_blocks_bytes"]; sizes = []
        for _ in range(12): ok(v, "head -c 40000000 /dev/urandom > extra; sync"); eq(v("rewind")["ok"], True); r = v("info"); sizes.append(r["disk_file_bytes"]); assert r["disk_blocks_bytes"] <= used + (1 << 20), (used, r)
        assert sizes[-1] <= sizes[0] + (4 << 20), sizes; intact(v, 8)
    finally:
        for b in live: b.p.kill(); b.p.wait()
        for n in names: subprocess.run([BB, "delete", "ubuntu", n], capture_output=True)

@test
def checkpoint_names_and_leaks():
    with Serve("alpine", "--checkpoints", "--snapshot") as s:
        for op in ("mark", "rewind", "unmark", "snapshot", "restore", "delete"):
            for bad in ("", "../x", "a/b", ".", "a b", "x" * 49, "a\0", 1): eq(s(op, name=bad)["ok"], False)
        for op in ("snapshot", "restore", "delete"): eq(s(op)["ok"], False)
        for n in range(16): eq(s("mark", name=f"m{n}")["ok"], True)
        eq(s("mark", name="m16")["error"], "too many marks"); eq(s.sh("echo ok")["stdout"], "ok\n")
        kids = subprocess.run(["pgrep", "-P", str(s.p.pid)], capture_output=True, text=True).stdout.split(); eq(len(kids), 1)
        s.p.kill(); s.p.wait(); time.sleep(.3) # the helper process goes away with the VMM, however that ended
        assert subprocess.run(["ps", "-p", kids[0]], capture_output=True).returncode != 0
    eq([x for x in os.listdir(CK / "alpine") if x.startswith(".")], [])
    # off by default: no operations, no helper process
    with Serve("alpine", "--snapshot") as s:
        for op in ("mark", "rewind", "unmark", "snapshot", "restore", "delete"): assert "--checkpoints" in s(op, name="x")["error"]
        eq(s("ping")["ok"], True); eq(subprocess.run(["pgrep", "-P", str(s.p.pid)], capture_output=True).stdout, b"")
    assert subprocess.run([BB, "serve", "--checkpoints", "--disk", "x", "alpine"], capture_output=True, stdin=subprocess.DEVNULL).returncode == 125; eq(run("alpine", "true", "--checkpoints").returncode, 125)
    for a in (["--from", "nope"], ["--from", "../alpine"], ["--from", "x", "--snapshot"], ["--from", "x", "--mem", "128"]): assert run("alpine", "true", *a).returncode in (2, 125)

@test
def read_many_and_wire_aliases():
    with Serve("alpine", "--snapshot") as s:
        blob = bytes(range(256)) * 20
        s("write", path="a", data="abc"); s("write", path="d/bin", data=base64.b64encode(blob).decode(), base64=True); s("write", path="empty", content="")
        eq(s("edit", path="a", old="bc", data="xyz")["ok"], True)
        eq(s("read_many", paths=["a", "empty"]), {"ok": True, "files": [{"path": "a", "stdout": "axyz", "size": 4, "truncated": False}, {"path": "empty", "stdout": "", "size": 0, "truncated": False}]})
        s.sh("ln -s /etc/passwd pw; mkfifo fifo; echo s > no; chmod 0 no")
        paths = ["d/bin", "missing", "a", "../etc/passwd", "pw", "fifo", "d", "no", "a"]
        r = s("read_many", paths=paths, base64=True); eq(r["ok"], False); eq([f["path"] for f in r["files"]], paths)
        eq(["error" in f for f in r["files"]], [False, True, False, True, True, True, True, True, False])
        eq(base64.b64decode(r["files"][0]["stdout"]), blob); eq(base64.b64decode(r["files"][8]["stdout"]), b"axyz")
        r = s("read_many", paths=["a", "d/bin"], limit=2); eq([(f["size"], f["truncated"]) for f in r["files"]], [(4, True), (5120, True)]); eq(r["files"][0]["stdout"], "ax")
        s.sh("for i in $(seq 128); do echo $i > n$i; done; head -c 10485760 /dev/zero > b1; cp b1 b2")
        eq([f["stdout"] for f in s("read_many", paths=[f"n{i}" for i in range(1, 129)])["files"]], [f"{i}\n" for i in range(1, 129)])
        r = s("read_many", paths=["b1", "b2", "a"], limit=16 << 20, base64=True); eq([f["truncated"] for f in r["files"]], [False, True, True]) # 16 MiB in total
        for bad in ({}, {"paths": []}, {"paths": "a"}, {"paths": ["a"] * 129}, {"paths": [""]}, {"paths": ["/etc/passwd"]}, {"paths": ["a", 1]}, {"paths": ["a"], "limit": -1}, {"paths": ["a"], "base64": 1}): eq(s("read_many", **bad)["ok"], False)
        eq(s("trim"), {"ok": True}); eq(s("read", path="a", base64=True)["content"], base64.b64encode(b"axyz").decode())

def many(s, *steps, **kw):
    """Steps are strings (cmd), lists (argv) or dicts. Checks what every reply must satisfy."""
    r = s("exec_many", commands=[{"cmd": x} if isinstance(x, str) else {"argv": x} if isinstance(x, list) else x for x in steps], **kw)
    if "error" in r: return r
    rows, codes = r["results"], [x["code"] for x in r["results"]]; bad = [c for c in codes if c]
    eq((r["ok"], r["code"]), (not bad and not r["timed_out"], 124 if r["timed_out"] else (bad or [0])[0])); eq([x["ok"] for x in rows], [c == 0 for c in codes])
    atomic = kw.get("atomic", True); eq(r["rolled_back"], atomic and (not r["ok"] or kw.get("dry_run", False))); eq("rewind_us" in r, r["rolled_back"]); eq("mark_us" in r, atomic)
    eq(r["stream_limit"], min(kw.get("limit", 16384), 262144 // len(steps) - 40))
    for x in rows:
        for k in ("stdout", "stderr"):
            data = base64.b64decode(x[k], validate=True) if kw.get("base64") else x[k].encode(); cut = x[k + "_truncated"]
            if kw.get("base64") or "\ufffd" not in x[k]: eq(len(data), x[k + "_bytes"])
            eq((k + "_total_bytes" in x, k + "_split" in x), (cut, cut and kw.get("capture") == "head_tail")); assert not cut or (x[k + "_total_bytes"] > x[k + "_bytes"] == r["stream_limit"])
    return r

@test
def exec_many_runs_each_step_like_exec():
    for image, o in (("alpine", ["--snapshot"]), ("ubuntu", ["--snapshot"]), ("ubuntu", ["--cpus", "4"]), ("alpine", [])):
        with Serve(image, *o) as s: # no --checkpoints: rollback needs no helper
            r = many(s, 'export TOKEN=inside; mkdir src; printf %s "$$"', {"cmd": 'printf "%s:%s" "$TOKEN" "$PWD"; cat >file', "env": {"TOKEN": "\U0001fa78"}, "cwd": "src", "stdin": "the text"}, ["cat", "src/file"], 'test -z "$TOKEN" && printf %s "$$"')
            eq(r["ok"], True); rows = r["results"]; assert rows[0]["stdout"] != rows[3]["stdout"]; eq([x["stdout"] for x in rows[1:3]], ["\U0001fa78:/workspace/src", "the text"]); eq(s("read", path="src/file")["content"], "the text")
            # the same commands one by one and in a group: same status, output and effects
            steps = [{"cmd": "echo out; echo err >&2; exit 5"}, {"argv": ["sh", "-c", "kill -9 $$"]}, {"argv": ["no-such-program"]}, {"argv": ["/etc/passwd"]}, {"cmd": "cat; id; pwd; env | sort; ls -l /proc/self/fd | wc -l; umask; ulimit -n", "stdin": "in\0put", "env": {"A": "1", "PATH": "/bin:/usr/bin"}, "cwd": "src"},
                     {"cmd": "ps 2>/dev/null | grep -c slee[p]; true"}, {"cmd": "sleep 60 & setsid sleep 60 & echo started"}, {"cmd": "ls /proc | grep -c '^[0-9]*$' >/dev/null; grep -l sleep /proc/[0-9]*/comm 2>/dev/null; echo none"}, {"argv": ["printf", "%s", "x" * 5000]}, {"cmd": "exec >&- 2>&-; true"}, {"cmd": "grep -E 'Cap|NoNew' /proc/self/status"}, {"cmd": "head -c 1", "stdin": "y" * 100000}]
            g = many(s, *steps, stop_on_error=False, atomic=False)["results"]; eq(len(g), len(steps))
            for x, y in zip(steps, g): z = s("exec", **x); eq((x, z["code"], z["stdout"], z["stderr"]), (x, y["code"], y["stdout"], y["stderr"]))
            r = many(s, {"cmd": "pwd", "cwd": "missing"}, "echo next", stop_on_error=False, atomic=False); eq([x["code"] for x in r["results"]], [126, 0]); assert "cwd" in r["results"][0]["stderr"]
            r = many(s, *["echo $$"] * 128, atomic=False); eq(len({x["stdout"] for x in r["results"]}), 128); eq(r["stream_limit"], 2008)
        eq((s.rc, s.err), (0, b""))

@test
def exec_many_is_all_or_nothing():
    for image, o in (("alpine", ["--snapshot"]), ("ubuntu", ["--checkpoints", "--snapshot"]), ("ubuntu", ["--checkpoints", "--cpus", "4"])):
        with Serve(image, *o) as s:
            s.sh("mkdir src; printf 'the text' > src/file; echo t > /tmp/t; head -c 3000000 /dev/urandom > big; md5sum big > sum; sync"); user = "--checkpoints" in o
            if user: eq(s("mark")["ok"], True); [eq(s("mark", name=f"u{i}")["ok"], True) for i in range(15)] # every mark is taken: the private one is extra
            s("write", path="src/file", content="current")
            r = many(s, "printf changed >src/file; rm big; echo x >/tmp/t; sync", "cat src/file", "exit 42", "touch other"); eq([x["code"] for x in r["results"]], [0, 0, 42]); eq(r["results"][1]["stdout"], "changed"); assert r["rewind_us"] > 0
            intact = lambda text: eq(s.sh("cat src/file /tmp/t; md5sum -c sum; ls")["stdout"], f"{text}t\nbig: OK\nbig\nsrc\nsum\n"); intact("current")
            r = many(s, "printf preview >src/file; rm -rf /workspace/big", "cat src/file", dry_run=True); eq((r["ok"], r["results"][1]["stdout"]), (True, "preview")); intact("current")
            r = many(s, "exit 12", "printf final >src/file", "exit 7", "cat src/file", atomic=False, stop_on_error=False); eq((r["code"], [x["code"] for x in r["results"]]), (12, [12, 0, 7, 0])); intact("final")
            r = many(s, "exit 1", "printf wrong >src/file", stop_on_error=False); eq([x["code"] for x in r["results"]], [1, 0]); intact("final")
            eq(many(s, "printf kept >src/file", "sync")["ok"], True); intact("kept")
            for i in range(30): eq(many(s, f"printf {i} >src/file; echo y >/tmp/t", "exit 1" if i % 3 else "echo t >/tmp/t")["ok"], i % 3 == 0); intact(str(i - i % 3))
            assert len({many(s, "cat /proc/sys/kernel/random/uuid; head -c 8 /dev/urandom | od -An -tx1", "exit 1")["results"][0]["stdout"] for _ in range(6)}) == 6 # no repeated randomness
            if user: eq(s("rewind")["ok"], True); intact("the text"); eq(s("rewind", name="u7")["ok"], True); intact("the text"); eq(s("mark", name="more")["error"], "too many marks")
            else: assert "--checkpoints" in s("mark")["error"]
        eq((s.rc, s.err), (0, b""))
    path = TOP / f"build/tmp/many-{os.getpid()}.img"
    try:
        with Serve("alpine", "--disk", str(path)) as s: # nothing could undo writes to a persistent disk
            for kw in ({}, {"dry_run": True}): r = s("exec_many", commands=[{"cmd": "touch wrong"}], **kw); eq(r["ok"], False); assert "atomic" in r["error"] and "results" not in r
            eq(many(s, "test ! -e wrong && echo a > f", "sync", atomic=False)["ok"], True)
        with Serve("alpine", "--disk", str(path)) as s: eq(s("read", path="f")["content"], "a\n")
    finally: path.unlink(missing_ok=True)

@test
def exec_many_captures_exact_bytes():
    blob = bytes(range(256)) * 500; b64 = lambda b: base64.b64encode(b).decode(); import random; rng = random.Random(5)
    keep = {"head": lambda b, n: b[:n], "tail": lambda b, n: b[-n:], "head_tail": lambda b, n: b[:n // 2] + b[-(n - n // 2):]}
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--snapshot") as s:
            for mode, f in keep.items():
                for limit in (1, 2, 3, 1003, 4096, 65536, 127999, 128000, 128001):
                    r = many(s, {"argv": ["cat"], "stdin": b64(blob), "stdin_base64": True}, {"cmd": "cat >&2", "stdin": b64(blob[::-1]), "stdin_base64": True}, base64=True, capture=mode, limit=limit, atomic=False); eq(r["ok"], True); n = r["stream_limit"]
                    for row, k, data in zip(r["results"], ("stdout", "stderr"), (blob, blob[::-1])):
                        assert base64.b64decode(row[k]) == (f(data, n) if n < len(data) else data), (mode, limit); eq(row.get(k + "_total_bytes"), len(data) if n < len(data) else None); eq(row.get(k + "_split"), n // 2 if mode == "head_tail" and n < len(data) else None)
                # written in odd pieces, slowly enough to be read in many parts
                sizes = [rng.randrange(1, 9000) for _ in range(25)]; total = sum(sizes); s("write", path="b", content=b64((blob * 3)[:total]), encoding="base64"); at = [sum(sizes[:i]) for i in range(25)]
                r = many(s, "; ".join(f"tail -c +{a + 1} b | head -c {z}" + ("; sleep .01" if i % 6 == 0 else "") for i, (a, z) in enumerate(zip(at, sizes))), capture=mode, limit=7001, base64=True, atomic=False); assert base64.b64decode(r["results"][0]["stdout"]) == f((blob * 3)[:total], 7001)
            # both halves of the reply completely full
            for n in (1, 8, 128): r = many(s, *["head -c 300000 /dev/zero; head -c 300000 /dev/zero >&2"] * n, limit=262144, atomic=False); eq([(x["stdout"], x["stderr"]) for x in r["results"]] == [("\0" * (262144 // n - 40),) * 2] * n, True); eq({x["stderr_total_bytes"] for x in r["results"]}, {300000})
            t = time.time(); r = many(s, "head -c 300000000 /dev/zero; printf end", capture="tail", limit=5); eq((r["results"][0]["stdout"], r["results"][0]["stdout_total_bytes"]), ("\0\0end", 300000003)); assert time.time() - t < 5
            eq(many(s, "printf '\\377\\n'")["results"][0]["stdout"], "\ufffd\n")

KEEP = {"head": lambda b, n: b[:n], "tail": lambda b, n: b[-n:] if n else b"", "head_tail": lambda b, n: b[:n // 2] + (b[-(n - n // 2):] if n else b"")}
def captured(r, mode, limit, out, err=b""):
    """A reply with base64:true against everything the command wrote."""
    for k, data in (("stdout", out), ("stderr", err)):
        cut = len(data) > limit; kept = KEEP[mode](data, limit) if cut else data
        assert base64.b64decode(r[k]) == kept, (mode, limit, k)
        eq([r[k + "_bytes"], r[k + "_truncated"], r.get(k + "_total_bytes"), r.get(k + "_split")], [len(kept), cut, len(data) if cut else None, limit // 2 if cut and mode == "head_tail" else None])

@test
def exec_capture_keeps_exact_bytes():
    import random
    blob = random.Random(6).randbytes(128001); b64 = lambda b: base64.b64encode(b).decode()
    def one(image, mode):
        rng = random.Random(mode + image)
        with Serve(image, "--snapshot") as s:
            both = lambda out, err, limit: s("exec", cmd="cat a; cat b >&2", capture=mode, limit=limit, base64=True)
            s("write", path="a", content=b64(blob), encoding="base64"); s("write", path="b", content=b64(blob[:70001][::-1]), encoding="base64")
            for limit in (0, 1, 2, 3, 7, 1003, 4095, 4096, 4097, 65535, 65536, 65537, 70000, 70001, 70002, 128000, 128001, 262144, 8 << 20): captured(both(blob, blob, limit), mode, limit, blob, blob[:70001][::-1])
            for n in (0, 1, 2, 3, 4): # around a tiny limit, no stream longer than it by accident
                for limit in (0, 1, 2, 3, 4, 5): captured(s("exec", argv=["cat"], stdin=b64(blob[:n]), stdin_base64=True, capture=mode, limit=limit, base64=True), mode, limit, blob[:n])
            sizes = [rng.randrange(1, 9000) for _ in range(20)]; cut = [sum(sizes[:i]) for i in range(21)] # odd pieces, some of them read one by one
            r = s("exec", cmd="; ".join(f"tail -c +{a + 1} a | head -c {n}" + ("; sleep .01" if i % 5 == 0 else "") for i, (a, n) in enumerate(zip(cut, sizes))), capture=mode, limit=7001, base64=True); captured(r, mode, 7001, blob[:cut[-1]])
            big = blob * 96; r = s("exec", argv=["cat"], stdin=b64(big[:12 << 20]), stdin_base64=True, capture=mode, limit=(8 << 20) - 1, base64=True); captured(r, mode, (8 << 20) - 1, big[:12 << 20]) # more than either end
            r = s.sh("head -c 9000000 /dev/zero; head -c 9000000 /dev/zero >&2", capture=mode, limit=8 << 20, base64=True); captured(r, mode, 8 << 20, bytes(9000000), bytes(9000000)) # the largest possible reply
            t = time.time(); r = s.sh("printf start; head -c 300000000 /dev/zero; printf end; exit 3", capture=mode, limit=6); eq((r["code"], r["stdout"], r["stdout_total_bytes"]), (3, {"head": "start\0", "tail": "\0\0\0end", "head_tail": "staend"}[mode], 300000008)); assert time.time() - t < 5
            eq(s.sh("printf '\\377\\n'", capture=mode)["stdout"], "\ufffd\n"); eq(s.sh("echo ok"), full("ok\n"))
    with cf.ThreadPoolExecutor(3) as ex: list(ex.map(lambda x: one(*x), [(i, m) for i in ("alpine", "ubuntu") for m in KEEP]))

@test
def exec_capture_is_checked_first_and_leaves_exec_alone():
    with Serve("alpine", "--snapshot") as s:
        for bad in ("middle", "", "Tail", "tail ", "tail\0", 1, True, [], {}, ["tail"]): r = s.sh("touch wrong", capture=bad); assert not r["ok"] and "capture" in r["error"] and "code" not in r, (bad, r)
        for kw in ({"limit": -1}, {"limit": (8 << 20) + 1}, {"timeout_ms": 0}, {"stdin_base64": True}, {"cwd": "/tmp"}, {"argv": ["true"]}): eq(s.sh("touch wrong", capture="tail", **kw)["ok"], False)
        eq(s.sh("ls -A"), full()); eq(s.sh("ls -A", capture=None), full()); eq(s.sh("printf 0123456789", limit=4), full("0123", stdout_truncated=True))
        eq(s("info")["exec_capture"], ["head", "tail", "head_tail"])
        r = s.sh("printf 0123456789", limit=4, capture="head"); assert 0 < r.pop("elapsed_us") < 5000000; eq(r, full("0123", stdout_truncated=True, stdout_bytes=4, stdout_total_bytes=10, stderr_bytes=0))
        for m in KEEP: eq(s.sh("true", capture=m, cwd="none")["ok"], False); eq(s("exec", argv=["missing"], capture=m)["code"], 127); eq(s.sh("kill -9 $$", capture=m)["code"], 137)

@test
def exec_capture_holds_with_timeouts_and_checkpoints():
    def one(image):
        with Serve(image, "--snapshot", "--checkpoints") as s:
            for mode in KEEP:
                t = time.time(); r = s.sh("printf first; sleep .05; printf last; sleep 40", timeout_ms=300, capture=mode, limit=4); assert .29 < time.time() - t < 1.5
                eq((r["code"], r["timed_out"], r["stdout"], r["stdout_total_bytes"]), (124, True, {"head": "firs", "tail": "last", "head_tail": "fist"}[mode], 9)); assert 299000 <= r["elapsed_us"] < 1500000, r
                r = s.sh("(setsid sh -c 'while :; do echo err >&2; done' &); trap '' TERM; yes", timeout_ms=200, capture=mode, limit=1000); eq((r["timed_out"], r["stdout_bytes"], r["stderr_bytes"]), (True, 1000, 1000)); assert set(r["stdout"]) == set("y\n") and set(r["stderr"]) == set("er\n")
                eq(user_procs(s), "1\n"); eq(s.sh("(sleep .1; touch late) & printf x", capture=mode)["stdout"], "x"); eq(s.sh("sleep .15; ls -A")["stdout"], "")
            s("mark"); eq(s.sh("printf 123456 | tee x", capture="tail", limit=2)["stdout"], "56"); s("rewind"); eq(s.sh("cat x || printf 654321", capture="tail", limit=2)["stdout"], "21"); s("unmark")
            name = f"capture{os.getpid()}"; eq(s("snapshot", name=name)["ok"], True)
            try:
                eq(s("restore", name=name)["ok"], True); eq(s.sh("printf 123456", capture="head_tail", limit=2)["stdout"], "16")
                with Serve(image, "--from", name) as b: eq(b("info")["exec_capture"], ["head", "tail", "head_tail"]); eq(b.sh("printf 123456", capture="tail", limit=2)["stdout"], "56")
            finally: s("delete", name=name)
    for image in ("alpine", "ubuntu"): one(image)

@test
def exec_many_checks_everything_first():
    with Serve("alpine", "--snapshot") as s:
        bad = [{"cmd": "x", "argv": ["true"]}, {}, {"cmd": "a\0b"}, {"argv": [""]}, {"argv": []}, {"argv": "x"}, {"cmd": "sh", "env": {"A=B": "bad"}}, {"cmd": "sh", "env": {"A": 1}}, {"cmd": "cd", "cwd": "../tmp"}, {"cmd": "x", "cwd": "a/.."}, {"cmd": "x", "cwd": "/tmp"}, {"cmd": "cat", "stdin": "x" * 262144}, {"cmd": "x" * 65536},
               {"cmd": "cat", "stdin": "!?", "stdin_base64": True}, {"cmd": "x", "stdin_base64": True}, {"cmd": "x", "timeout_ms": 5}, {"cmd": 1}, "echo", 7, None, ["x"], {"cmd": "x", "env": {"A": "x" * 200000, "B": "y" * 100000}}]
        for x in bad:
            for a in (True, False): r = s("exec_many", commands=[{"cmd": "touch wrong"}, x], atomic=a); assert not r["ok"] and r["error"] and "results" not in r, (x, r)
        for kw in ({"commands": []}, {}, {"commands": "x"}, {"commands": {"a": "b"}}, {"commands": ["x"]}, {"commands": [{"cmd": "touch wrong"}] * 129}):
            r = s("exec_many", **kw); eq(r["ok"], False); assert "error" in r, kw
        for kw in ({"limit": 0}, {"limit": 262145}, {"limit": "1"}, {"timeout_ms": 0}, {"timeout_ms": 120001}, {"capture": "middle"}, {"capture": 1}, {"atomic": 1}, {"dry_run": True, "atomic": False}, {"stop_on_error": "no"}, {"base64": 0}):
            r = s("exec_many", commands=[{"cmd": "touch wrong"}], **kw); assert not r["ok"] and "results" not in r, (kw, r)
        for line in (b'{"op":"exec_many","commands":[{"cmd":"touch wrong"},]}', b'{"op":"exec_many","commands":[{"cmd":"touch wrong"} {"cmd":"x"}]}', b'{"op":"exec_many","commands":[{"cmd":"touch wrong"}}', b'{"op":"exec_many","commands":[{"cmd":"touch wrong","x":[{]}]}', b'{"op":"exec_many","commands":[{"cmd":"touch wrong"}', b'{"op":"exec_many","commands":[,{"cmd":"touch wrong"}]}'): eq(s.raw(line)["ok"], False)
        eq(s.sh("ls -A")["stdout"], ""); eq(many(s, ("true;" * 13107)[:65535], atomic=False)["ok"], True)
        r = many(s, ["missing-command"], "exit 124", "printf hi", stop_on_error=False, limit=3, capture="head_tail"); eq([x["code"] for x in r["results"]], [127, 124, 0]); eq((r["timed_out"], r["results"][0]["stderr_truncated"], r["results"][2]["stdout"]), (False, True, "hi"))
        eq(s.raw(b' { "op" : "exec_many" , "commands" : [ { "cmd" : "echo \\"]}{[\\"" , "env" : { "A" : "]" } , "cwd" : null } , { "argv" : [ "echo" , "}" ] } ] , "id" : 9 } ')["id"], 9)

@test
def exec_many_shares_one_deadline():
    for image in ("alpine", "ubuntu"):
        with Serve(image, "--snapshot") as s:
            s("write", path="x", content="base"); t = time.time()
            r = many(s, "printf 1 >x; sleep .1", "printf started; sleep 40", "echo late", stop_on_error=False, timeout_ms=300); assert .29 < time.time() - t < 1.5; eq((r["code"], r["timed_out"], len(r["results"])), (124, True, 2)); eq((r["results"][1]["timed_out"], r["results"][1]["stdout"]), (True, "started")); eq(s("read", path="x")["content"], "base")
            eq(many(s, "(sleep .06; touch late) &", "sleep .18; test ! -e late", atomic=False)["ok"], True) # nothing outlives its step
            r = many(s, "trap '' TERM; while :; do :; done", "touch y", timeout_ms=100, atomic=False); eq((r["results"][0]["timed_out"], len(r["results"])), (True, 1)); eq(s.sh("ls")["stdout"], "x\n")
            r = many(s, ":(){ :|:& };:; sleep .1", "yes | head -c 20000000 >&2; yes", "echo no", timeout_ms=700, stop_on_error=False, limit=100, capture="tail"); eq((r["timed_out"], len(r["results"])), (True, 2)); assert r["results"][1]["stdout"] in ("y\n" * 50, "\ny" * 50); eq(s.sh("cat x")["stdout"], "base")
            sums = [x["elapsed_us"] for x in many(s, "sleep .05", "true", "sleep .1")["results"]]; assert 50000 <= sums[0] < 90000 and sums[1] < 40000 and 100000 <= sums[2] < 160000, sums
            # the time may also run out between two steps
            for i in range(12): r = many(s, *["sleep .01"] * 128, timeout_ms=30 + i, atomic=False); eq(r["timed_out"], True); assert len(r["results"]) < 12

@test
def real_workloads_survive_rollback():
    # What an agent does to a project: generate, refactor, search, sort, archive and check it. Results are compared
    # with the same work done on the host, and a bad change in the middle is rolled back.
    files = {f"src/p{i % 20}/m{i}.txt": "".join(f"def f{i}_{j}(): return old_name({i * j})\n" for j in range(40)) for i in range(600)}
    new = {k: v.replace("old_name", "new_name") for k, v in files.items()}
    digest = lambda fs: hashlib.sha256("".join(f"{hashlib.sha256(v.encode()).hexdigest()}  {k}\n" for k, v in sorted(fs.items())).encode()).hexdigest()
    gen = """awk 'BEGIN { for (i = 0; i < 600; i++) { d = "src/p" i % 20; if (i < 20) system("mkdir -p " d); f = d "/m" i ".txt"; for (j = 0; j < 40; j++) printf "def f%d_%d(): return old_name(%d)\\n", i, j, i * j > f; close(f) } }'"""
    tree_sum = "find src -type f | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1"
    numbers = [(i * 7919 + 13) % 200003 for i in range(200000)]
    sort = "awk 'BEGIN { for (i = 0; i < 200000; i++) print (i * 7919 + 13) % 200003 }' | sort -n | sha256sum | cut -d' ' -f1"
    sorted_sum = hashlib.sha256("".join(f"{n}\n" for n in sorted(numbers)).encode()).hexdigest()
    def ok(s, cmd): r = s.sh(cmd, timeout_ms=60000); eq((r["code"], r["stderr"]), (0, "")); return r["stdout"].strip()
    def one(image, o):
        with Serve(image, "--checkpoints", *o) as s:
            ok(s, gen); eq(ok(s, tree_sum), digest(files)); eq(ok(s, "grep -rl old_name src | wc -l"), "600"); eq(s("mark")["ok"], True)
            ok(s, "find src -name '*.txt' | xargs sed -i 's/old_name/broken/; s/def //'; rm -rf src/p3; sync"); assert ok(s, tree_sum) != digest(files)
            eq(s("rewind")["ok"], True); eq(s("unmark")["ok"], True); eq(ok(s, tree_sum), digest(files))
            ok(s, "find src -name '*.txt' | xargs -n 50 -P 4 sed -i 's/old_name/new_name/'"); eq(ok(s, tree_sum), digest(new))
            ok(s, "tar -cf - src | gzip > a.tgz; mkdir x; gzip -dc a.tgz | tar -xf - -C x; diff -r src x/src"); eq(ok(s, f"cd x; {tree_sum}"), digest(new))
            ok(s, "for i in 1 2 3 4; do (%s > s$i) & done; wait" % sort); eq(ok(s, "cat s1 s2 s3 s4 | uniq -c | awk '{print $1, $2}'"), f"4 {sorted_sum}")
            if image == "ubuntu": eq(ok(s, """perl -e 'my %h; my $n = 0; for my $f (glob "src/*/*.txt") { open my $i, "<", $f; while (<$i>) { $h{$1}++ if /return (\\w+)/; $n += $1 if /\\((\\d+)\\)$/ } } print "$h{new_name} $n"'"""), f"24000 {sum(i * j for i in range(600) for j in range(40))}")
        eq(s.rc, 0)
    with cf.ThreadPoolExecutor(3) as ex: list(ex.map(lambda a: one(*a), (("alpine", ["--snapshot"]), ("ubuntu", ["--snapshot"]), ("ubuntu", ["--cpus", "4", "--mem", "512"]))))

@test
def protocol_errors_are_recoverable():
    with Serve("alpine", "--snapshot") as s:
        for bad in (b"nope", b"{", b"[]", b'{"op":1}', b"{}", b'{"op":"zap"}', b'{"op":"exec"}', b'{"op":"exec","cmd":"x","limit":-1}', b'{"op":"exec","cmd":"x","timeout_ms":1.5}',
                    b'{"op":"exec","cmd":"\\ud800"}', b'{"op":"exec","cmd":"a\\u0000b"}', b'{"op":"read","path":"x","encoding":"rot13"}', b'{"op":"write","path":"x","encoding":"base64","content":"a"}'):
            r = s.raw(bad); assert r["ok"] is False and r["error"], (bad, r)
        r = s.raw(b"x" * (65 << 20)); eq(r["ok"], False)
        eq(s.raw(b' { "id" : 42 , "op" : "ping" } \r'), {"id": 42, "ok": True})
        eq(s("ping", id='q"1'), {"id": 'q"1', "ok": True})
        i = s("info"); eq((i["ok"], i["network"], i["host_shares"], i["guest_arch"], i["start"]), (True, False, False, "aarch64", "snapshot"))
        # pipelined requests keep their order
        s.p.stdin.write(b"".join(b'{"id":%d,"op":"exec","cmd":"echo %d"}\n' % (n, n) for n in range(50))); s.p.stdin.flush()
        for n in range(50): r = json.loads(s.p.stdout.readline()); eq((r["id"], r["stdout"]), (n, f"{n}\n"))

@test
def hostile_guests_stay_contained():
    def bomb():
        with Serve("alpine", "--snapshot") as s:
            r = s.sh(":(){ :|:& };:", timeout_ms=500); assert r["ok"]; time.sleep(1); assert s("ping")["ok"]
            s.sh("kill -9 -1", timeout_ms=2000)
            for _ in range(20):
                if s.sh("echo alive", timeout_ms=3000).get("stdout") == "alive\n": break
            else: raise AssertionError("dead after fork bomb")
    def oom():
        with Serve("ubuntu", "--mem", "128") as s:
            r = s.sh("a=xxxxxxxxxxxxxxxx; while :; do a=$a$a; done", timeout_ms=20000); assert r["ok"] and not r["timed_out"] and r["code"] in (2, 137), r
            eq(s.sh("echo alive")["stdout"], "alive\n")
    def tmp():
        with Serve("alpine", "--mem", "128") as s:
            r = s.sh("head -c 1073741824 /dev/zero > /tmp/x", timeout_ms=20000); assert r["code"] != 0, r
            assert int(s.sh("wc -c < /tmp/x")["stdout"]) > 30 << 20; eq(s.sh("rm -f /tmp/x; echo alive")["stdout"], "alive\n")
    with cf.ThreadPoolExecutor() as ex:
        for f in [ex.submit(x) for x in (bomb, oom, tmp)]: f.result()

@test
def large_files_load_in_reasonable_pieces():
    for o in MODES.values(): eq(run("ubuntu", "cat /sys/block/vda/queue/read_ahead_kb", *o).stdout, b"1024\n")

@test
def developer_tasks_work():
    sys.path.insert(0, str(TOP / "bench")); from developer_tasks import task, TOOLS
    for image in TOOLS: # only with the images of scripts/setup-dev.sh
        if not (TOP / f"build/images/{image}.img").exists(): print(f"     no {image} image, skipped"); continue
        for i, o in enumerate(MODES.values()):
            with Serve(image, *o) as s:
                t = task(image, i)
                for cmd, want in t.steps * 2: eq(s.sh(cmd), full(want))
                eq(s.sh(t.probe)["stdout"].split("|")[1], "1000"); eq([(x["stdout"], x["stderr"]) for x in s("exec_many", commands=[{"cmd": c} for c, _ in t.steps])["results"]], [(w, "") for _, w in t.steps])

@test
def clones_are_independent():
    def one(n):
        with Serve("alpine", "--snapshot") as s:
            s("write", path="mine", content=str(n))
            return s.sh("cat mine; echo; ls | wc -l; head -c 16 /dev/urandom | od -An -tx1; cat /proc/sys/kernel/random/uuid; date +%s")["stdout"].split("\n")
    with cf.ThreadPoolExecutor(16) as ex: out = list(ex.map(one, range(32)))
    for n, o in enumerate(out): eq(o[:2], [str(n), "1"]); assert abs(int(o[4]) - time.time()) < 10, o
    eq(len({o[2] for o in out}), 32); eq(len({o[3] for o in out}), 32)

@test
def disposable_by_default_persistent_on_request():
    run("alpine", "echo x > keep"); assert run("alpine", "cat keep").returncode != 0
    d = TOP / f"build/tmp/test-{os.getpid()}.img"
    try:
        eq(run("alpine", "echo kept > keep; head -c 5242880 /dev/urandom > r; sha256sum r > sum", "--disk", str(d)).returncode, 0)
        eq(run("alpine", "cat keep; sha256sum -c sum", "--disk", str(d)).stdout, b"kept\nr: OK\n")
        with Serve("alpine", "--disk", str(d)) as s:
            s("ping"); r = run("alpine", "true", "--disk", str(d)); eq(r.returncode, 125); assert b"in use" in r.stderr
        eq(subprocess.run([str(TOP / ".cache/tools/bin/e2fsck"), "-fn", str(d)], capture_output=True).returncode, 0)
        # after SIGKILL the journal still recovers fsynced data
        s = Serve("alpine", "--disk", str(d)); eq(s.sh("echo safe > crash; sync")["code"], 0); s.p.kill(); s.p.wait()
        eq(run("alpine", "cat crash", "--disk", str(d)).stdout, b"safe\n")
    finally: d.unlink(missing_ok=True)

@contextlib.contextmanager
def private_home(*names):
    """Snapshots made here leave the default ones untouched."""
    h = TOP / f"build/tmp/home-{os.getpid()}-{threading.get_ident()}"; h.mkdir()
    try:
        for f in ("Image", "initramfs.cpio", *names): (h / f).symlink_to(TOP / "build" / f)
        yield h, {**os.environ, "BLOODBOX_HOME": str(h)}
    finally:
        for x in sorted(h.rglob("*"), reverse=True):
            x.rmdir() if x.is_dir() and not x.is_symlink() else x.unlink()
        h.rmdir()

@test
def smp_and_restore():
    r = run("alpine", "nproc; for i in 1 2 3 4; do (i=0; while [ $i -lt 100000 ]; do i=$((i+1)); done; echo done) & done; wait", "--cpus", "4")
    eq(r.stdout, b"4\n" + b"done\n" * 4)
    with private_home("images") as (_, env):
        r = subprocess.run([BB, "snapshot", "--cpus", "4", "--mem", "512", "alpine"], env=env, capture_output=True); eq(r.returncode, 0)
        for _ in range(3):
            r = run("alpine", "nproc; for i in 1 2 3 4; do (sleep 0.05; echo done) & done; wait", "--snapshot", env=env); eq(r.stdout, b"4\n" + b"done\n" * 4)

def interpreter_in_snapshot(image, cmd, name):
    if not (TOP / f"build/images/{image}.img").exists(): print(f"skip {name}: make dev-images"); return
    with private_home("images") as (_, env):
        eq(subprocess.run([BB, "snapshot", image], env=env, capture_output=True).returncode, 0)
        def exits(s): n = s("info")["vm_exits"]; eq(s.sh(cmd)["stdout"], "1\n"); return s("info")["vm_exits"] - n
        seen = set()
        for idle in (0, 1.5): # the idle trim leaves what all VMs share
            with Serve(image, "--snapshot", env=env) as s:
                eq(s.sh("ls -A . /tmp")["stdout"], ".:\n\n/tmp:\n"); eq(s.sh("cat /proc/[0-9]*/comm | grep -E '^(node|python)'")["stdout"], "")
                seen.add(s.sh("head -c 16 /dev/urandom | od -An -tx1")["stdout"]); time.sleep(idle)
                n = exits(s); assert n < 60, n # reading the files takes over 100
                eq(s("trim")["ok"], True); n = exits(s); assert n > 60, n # asked for, it drops everything
        eq(len(seen), 2)

@test
def node_in_snapshot(): interpreter_in_snapshot("node", "node -e 'console.log(1)'", "node_in_snapshot")
@test
def python_in_snapshot(): interpreter_in_snapshot("python", "python3 -c 'print(1)'", "python_in_snapshot")

@test
def unusable_interpreters_do_not_prevent_a_snapshot():
    with private_home("builder.cpio") as (h, env):
        (h / "images").mkdir(); img, tar = h / "images/fake.img", h / "fake.tar"
        tar.write_bytes(gzip.decompress(next((TOP / ".cache/dl").glob("alpine-minirootfs-*.tar.gz")).read_bytes()))
        with tarfile.open(tar, "a") as t:
            for name, body in (("node", b"#!/bin/sh\nsleep 1000 &\nexit 3\n"), ("python3", b"#!/bin/sh\nsleep 1000\n")): # one fails, one hangs
                f = tarfile.TarInfo(f"./usr/bin/{name}"); f.size, f.mode = len(body), 0o755; t.addfile(f, io.BytesIO(body))
        subprocess.run([TOP / ".cache/tools/bin/mke2fs", "-q", "-F", "-t", "ext4", "-b", "4096", img, "256m"], check=True)
        subprocess.run([BB, "_build", img, tar], env=env, check=True, capture_output=True)
        eq(subprocess.run([BB, "snapshot", "fake"], env=env, capture_output=True, timeout=30).returncode, 0)
        eq(run("fake", "pidof sleep; command -v node; ls -A /tmp", "--snapshot", env=env).stdout, b"/usr/bin/node\n")

@test
def timers_after_restore():
    with Serve("alpine", "--snapshot") as s:
        t = time.time(); eq(s.sh("sleep 0.3")["code"], 0); assert .29 < time.time() - t < .5
        a = float(s.sh("cut -d' ' -f1 /proc/uptime")["stdout"]); time.sleep(1); b = float(s.sh("cut -d' ' -f1 /proc/uptime")["stdout"]); assert .95 < b - a < 1.2, (a, b)

@test
def vmm_is_sandboxed_and_quiet():
    with Serve("alpine", "--snapshot") as s:
        s("ping"); pid = s.p.pid
        r_, w_ = os.pipe(); os.set_inheritable(w_, True) # a careless caller leaks a descriptor into the VMM
        q = subprocess.Popen([BB, "serve", "--snapshot", "alpine"], stdin=-1, stdout=-1, close_fds=False)
        q.stdin.write(b'{"op":"ping"}\n'); q.stdin.flush(); q.stdout.readline(); os.close(w_)
        import select; assert select.select([r_], [], [], 1)[0] and os.read(r_, 1) == b"", "VMM kept an inherited descriptor"
        q.stdin.close(); q.wait(); os.close(r_)
        o = subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-i"], capture_output=True).stdout; eq(o, b"")
        import ctypes; lib = ctypes.CDLL("/usr/lib/libsandbox.1.dylib")
        for op in (b"file-read-data", b"file-write-create", b"network-outbound", b"process-fork", b"process-exec*", b"mach-lookup"):
            assert lib.sandbox_check(pid, op, 0) != 0, op
        time.sleep(3.5) # past the one-off idle trim and the page reports it causes
        c0 = cpu_seconds(pid); time.sleep(2)
        assert cpu_seconds(pid) - c0 < .015 # an idle VM uses about 0.15 ms in 2 s. ps shows steps of 10 ms, and one may fall into this time

@test
def own_streams_by_name():
    for image in ("alpine", "ubuntu"):
        r = run(image, "echo out > /dev/stdout; echo err > /dev/stderr; echo more >> /proc/self/fd/2"); eq((r.returncode, r.stdout, r.stderr), (0, b"out\n", b"err\nmore\n"))
        with Serve(image) as s: eq(s("exec", cmd="cat /dev/stdin; id -u; stat -Lc %u /proc/self/fd/0", stdin="in\n")["stdout"], "in\n1000\n1000\n")

@test
def bad_usage():
    for a in (["run", "nope", "true"], ["run", "../alpine", "true"], ["run", "alpine"], ["run", "--mem", "1", "alpine", "true"], ["frob"], ["run", "--snapshot", "--mem", "128", "alpine", "true"]):
        r = subprocess.run([BB, *a], capture_output=True); assert r.returncode in (2, 125) and r.stderr and not r.stdout, (a, r)

def main():
    want = sys.argv[1:]
    todo = [t for t in TESTS if not want or t.__name__ in want]
    before = set(os.listdir(TOP / "build/tmp")); bad = 0
    def go(t):
        t0 = time.time()
        try: t(); return t, None, time.time() - t0
        except Exception as e:
            import traceback; return t, traceback.format_exc(limit=3), time.time() - t0
    with cf.ThreadPoolExecutor(4) as ex:
        for t, err, dt in ex.map(go, todo):
            print(f"{'FAIL' if err else 'ok  '} {t.__name__} ({dt:.2f}s)"); bad += bool(err)
            if err: print(err[-1500:])
    left = set(os.listdir(TOP / "build/tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(todo)} tests, {bad} failed"); sys.exit(bool(bad))
main()
