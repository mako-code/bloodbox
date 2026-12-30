#!/usr/bin/env python3
"""Resident interpreters against real VMs: python3 -I tests/test_cells.py [TEST...]
Shell on Alpine and Ubuntu, Python and JavaScript on their images when these are there (make dev-images), with one and with four virtual CPUs."""
import base64, concurrent.futures as cf, json, os, pathlib, random, subprocess, sys, tempfile, threading, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
HAVE = [i for i in ("alpine", "ubuntu", "python", "node") if (TOP / f"build/images/{i}.img").exists()]
LANG = {"alpine": "shell", "ubuntu": "shell", "python": "python", "node": "javascript"}
ALL = bytes(range(256))
RUNS = []
b64 = lambda b: base64.b64encode(b).decode()
# The same small programs in each language: v is a variable, and out() prints without a newline.
SAY = {"shell": 'printf %s "$v"', "python": "print(v, end='')", "javascript": "process.stdout.write(String(v))"}
PUT = {"shell": "v={}", "python": "v = {}", "javascript": "globalThis.v = {}"}
END = {"shell": "return {}", "python": "raise SystemExit({})", "javascript": "throw {}"}
NAP = {"shell": "sleep 60", "python": "import time; time.sleep(60)", "javascript": "new Promise(r => setTimeout(r, 60000))"}
FILE = {"shell": "printf {1} > {0}", "python": "open('{0}', 'w').write('{1}') and None", "javascript": "require('fs').writeFileSync('{0}', '{1}')"}


def eq(a, b): assert a == b, f"{a!r:.600} != {b!r:.600}"


class Box:
    def __init__(self, image, *opts):
        self.image, self.lang = image, LANG[image]
        self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=-1, stdout=-1); self.dog = threading.Timer(60, self.p.kill); self.dog.start()
    def raw(self, line): self.p.stdin.write(line + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def __call__(self, op, **kw): return self.raw(json.dumps({"op": op, **kw}).encode())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def no(self, op, **kw): r = self(op, **kw); assert not r["ok"] and "error" in r and "code" not in r, (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0): r = self.ok("exec", cmd=cmd); eq((r["code"], cmd), (code, cmd)); return r["stdout"]

    def cell(self, source, code=0, running=None, op=None, trial=False, **kw):
        """Checks what every reply to a cell must satisfy."""
        op = op or self.lang; r = self.ok("trial", language=op, source=source, **kw) if trial else self.ok(op, source=source, **kw)
        eq((r["code"], source[:200], r["stderr"] if code == 0 else ""), (code, source[:200], "")); eq(type(r["running"]), bool); eq("rewind_us" in r, trial)
        if running is not None: eq((r["running"], source[:200]), (running, source[:200]))
        assert not (r["timed_out"] and r["running"]) and r["elapsed_us"] >= 0; eq(r["timed_out"], code == 124)
        for k in ("stdout", "stderr"):
            eq((k + "_total_bytes" in r, k + "_split" in r), (r[k + "_truncated"], r[k + "_truncated"] and kw.get("capture") == "head_tail"))
            if kw.get("base64"): r[k] = base64.b64decode(r[k], validate=True); eq(len(r[k]), r[k + "_bytes"])
        return r

    def out(self, source, **kw): return self.cell(source, running=True, **kw)["stdout"]
    def put(self, v): self.cell(PUT[self.lang].format(v), running=True)
    def say(self, **kw): return self.out(SAY[self.lang], **kw)
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); rc = self.p.wait(20); self.p.stdout.close(); self.dog.cancel()
        if not a[0]: eq((rest, rc), (b"", 0))


def test(*opts, only=("shell", "python", "javascript")):
    def add(f):
        def one(image, cpus):
            with Box(image, "--cpus", str(cpus), *opts) as vm: f(vm)
        RUNS.extend((f.__name__, f"{image}/{cpus}", lambda image=image, cpus=cpus: one(image, cpus)) for image in HAVE if LANG[image] in only for cpus in (1, 4)); return f
    return add
def alone(f): RUNS.append((f.__name__, "", f)); return f


@test()
def state_stays(vm):
    vm.put(5); eq(vm.say(), "5"); pid = {"shell": "echo $$", "python": "import os; print(os.getpid())", "javascript": "console.log(process.pid)"}[vm.lang]; first = vm.out(pid)
    r = vm.cell(END[vm.lang].format(7), code=7 if vm.lang != "javascript" else 1, running=True); eq(vm.out(pid), first); eq(vm.say(), "5")
    vm.cell(FILE[vm.lang].format("f", "x"), running=True); eq(vm.sh("cat f"), "x"); vm.sh("echo y > f; exit 3", 3); eq(vm.say(), "5") # commands in between change nothing
    for close in range(2): eq(vm.ok("cell_close", id="c"), {"id": "c", "ok": True, "running": False}) # also when there is none
    vm.cell({"shell": 'test -z "$v"', "python": "try: v\nexcept NameError: print(1)", "javascript": "console.log(typeof v)"}[vm.lang], running=True); assert vm.out(pid) != first
    eq(vm.sh("cat f"), "y\n"); r = vm.ok(vm.lang, source=SAY[vm.lang], id=12); eq(r["id"], 12)


@test()
def isolation_is_that_of_a_command(vm):
    vm.sh("grep -E '^(Uid|Gid|Groups|Cap|NoNewPrivs)' /proc/self/status > want; pwd >> want; env | sort | grep -vE '^(_|SHLVL|OLDPWD|PWD|[A-Z_]*VERSION|GPG_KEY|PYTHON.*)=' >> want; ulimit -n >> want")
    sh = "grep -E '^(Uid|Gid|Groups|Cap|NoNewPrivs)' /proc/self/status > got; pwd >> got; env | sort | grep -vE '^(_|SHLVL|OLDPWD|PWD|[A-Z_]*VERSION|GPG_KEY|PYTHON.*)=' >> got; ulimit -n >> got; cat > stdin"
    vm.cell({"shell": sh, "python": f"import subprocess; subprocess.run({sh!r}, shell=True)", "javascript": f"require('child_process').execSync({json.dumps(sh)}, {{stdio: 'inherit'}}); 0"}[vm.lang], running=True)
    vm.sh("cmp got want; test ! -s stdin; grep -q 'CapEff:.0000000000000000' got; grep -q 'NoNewPrivs:.1' got")
    # Nothing of the agent's is open in the interpreter, and the cell of a shell cannot be changed from inside.
    pid = vm.ok("exec", cmd="for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -qE '_bb_next|os.set_inheritable|fs.readSync' && basename $p; done")["stdout"].split()[0]
    fds = vm.sh(f"for f in /proc/{pid}/fd/*; do readlink $f; done").split("\n")[:-1]; assert len({f for f in fds if f.startswith("socket:")}) == 1 and not [f for f in fds if f.startswith(("/dev/v", "/proc", "/sys", "/workspace"))], fds
    if vm.lang == "shell": vm.cell("echo x > /proc/self/fd/4", code=1 if vm.image == "alpine" else 2, running=True); vm.cell("chmod 777 /proc/self/fd/4", code=1, running=True)


@test()
def output_and_limits(vm):
    big = {"shell": "cat all all all; cat all >&2", "python": "import sys; b = bytes(range(256)); sys.stdout.buffer.write(b*3); sys.stderr.buffer.write(b); 0", "javascript": "const b = Buffer.from([...Array(256).keys()]); process.stdout.write(Buffer.concat([b, b, b])); process.stderr.write(b); 0"}[vm.lang]
    vm.ok("write", path="all", content=b64(ALL), encoding="base64")
    def go(**kw): r = vm.ok(vm.lang, source=big if vm.lang != "javascript" else "{" + big + "}", base64=True, **kw); eq((r["code"], r["running"]), (0, True)); return base64.b64decode(r["stdout"]), base64.b64decode(r["stderr"]), r
    eq(go()[:2], (ALL * 3, ALL)); eq(go(limit=0)[2]["stdout_total_bytes"], 768)
    for cap, want in (("head", ALL[:7]), ("tail", ALL[-7:]), ("head_tail", ALL[:3] + ALL[-4:])): o, e, r = go(limit=7, capture=cap); eq((o, e, r["stdout_total_bytes"], r["stderr_total_bytes"], r.get("stdout_split")), (want, want, 768, 256, 3 if cap == "head_tail" else None))
    n = 9_000_000; r = vm.ok(vm.lang, source={"shell": f"head -c {n} /dev/zero", "python": f"print(chr(0)*{n}, end='')", "javascript": f"process.stdout.write('\\0'.repeat({n}))"}[vm.lang], limit=8 << 20, base64=True); eq((r["stdout_total_bytes"], r["stdout_bytes"], r["code"], r["running"]), (n, 8 << 20, 0, True))
    text = {"shell": "echo 'é☃😀'; printf '\\377'", "python": "print('é☃😀'); sys.stdout.buffer.write(b'\\xff'); 0", "javascript": "console.log('é☃😀'); process.stdout.write(Buffer.from([255])); 0"}[vm.lang]; eq(vm.out(text), "é☃😀\n\ufffd")


@test()
def large_sources(vm):
    pad = {"shell": "#", "python": "#", "javascript": "//"}[vm.lang]; size = 1 << 20
    src = PUT[vm.lang].format(8) + "\n" + pad; src += "x" * (size - len(src)); vm.cell(src, running=True, timeout_ms=60000); eq(vm.say(), "8"); vm.no(vm.lang, source=src + "x")
    # The source is still being sent while the output of a job from before fills the pipes.
    if vm.lang != "javascript": noise = "yes &" if vm.lang == "shell" else "import subprocess; p = subprocess.Popen(['yes'])"; vm.cell(noise, running=True, limit=10); eq([vm.cell(src, running=True, limit=10, timeout_ms=60000)["code"] for _ in range(3)], [0] * 3)
    vm.ok("cell_close"); eq(vm.sh("grep -l '^yes' /proc/[0-9]*/comm 2>/dev/null | wc -l"), "0\n"); vm.put(3); eq(vm.say(), "3")


@test()
def time_runs_out(vm):
    vm.ok("process_start", process=7, cmd="echo up; exec cat"); vm.put(1); start = time.time()
    r = vm.cell({"shell": "printf here; sleep 1000 & setsid sleep 1001 & sleep 60", "python": "import subprocess, time; print('here', end=''); subprocess.Popen(['sleep', '1000']); subprocess.Popen(['sleep', '1001'], start_new_session=True); time.sleep(60)",
                 "javascript": "process.stdout.write('here'); const {spawn} = require('child_process'); spawn('sleep', ['1000']); spawn('sleep', ['1001'], {detached: true}); new Promise(r => setTimeout(r, 60000))"}[vm.lang], code=124, running=False, timeout_ms=500)
    assert time.time() - start < 5; eq(r["stdout"], "here"); eq(vm.sh("grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null | wc -l"), "0\n")
    eq(vm.ok("process_io", process=7, stdin="on", wait_ms=2000)["stdout"], "up\n" if False else vm_pipe(vm)) if False else None
    got = "".join(vm.ok("process_io", process=7, stdin="" if i else "x", wait_ms=50)["stdout"] for i in range(9))
    eq(got, "up\nx"); vm.cell({"shell": 'test -z "$v"', "python": "assert 'v' not in globals()", "javascript": "if (typeof v !== 'undefined') throw 1"}[vm.lang], running=True) # a new one
    start = time.time(); vm.cell({"shell": "while :; do :; done", "python": "while True: pass", "javascript": "for (;;);"}[vm.lang], code=124, running=False, timeout_ms=300); assert time.time() - start < 5
    vm.ok("process_close", process=7)


@test(only=("shell", "python"))
def forked_cells(vm):
    py = vm.lang == "python"; vm.put(1); vm.cell("sleep 1000 &" if not py else "import subprocess, os; keep = subprocess.Popen(['sleep', '1000'])", running=True); sleeps = lambda: sorted(vm.sh("for p in $(grep -l '^sleep' /proc/[0-9]*/comm 2>/dev/null); do tr '\\0' ' ' < ${p%comm}cmdline; echo; done").split("\n")[:-1]); eq(sleeps(), ["sleep 1000 "])
    # It sees everything and changes files only. What it starts ends with it, however well hidden; what was there before stays.
    src = 'printf %s "$v"; v=2; echo in > file; setsid sleep 2000 & (sleep 2001 &); exit 42' if not py else "print(v, end=''); v = 2; open('file', 'w').write('in\\n'); subprocess.Popen(['sleep', '2000'], start_new_session=True)\nif not os.fork():\n    os.setsid(); os.fork() or os.execvp('sleep', ['sleep', '2001']); os._exit(0)\nraise SystemExit(42)"
    for _ in range(3): eq(vm.cell(src, code=42, running=True, forked=True)["stdout"], "1"); eq(sleeps(), ["sleep 1000 "]); eq((vm.say(), vm.sh("cat file")), ("1", "in\n"))
    eq(vm.out(SAY[vm.lang], forked=False), "1"); vm.cell("kill -9 $(sh -c 'echo $PPID')" if not py else "os.kill(os.getpid(), 9)", code=137, running=True, forked=True); eq(vm.say(), "1")
    big = "head -c 300000 /dev/zero; head -c 300000 /dev/zero >&2" if not py else "import sys; sys.stdout.write(chr(0) * 300000); sys.stderr.write(chr(0) * 300000); 0"; r = vm.ok(vm.lang, source=big, forked=True, limit=400000); eq((r["stdout_bytes"], r["stderr_bytes"], r["running"]), (300000, 300000, True))
    r = vm.cell("printf a; sleep 60" if not py else "import time; print('a', end=''); time.sleep(60)", code=124, running=False, forked=True, timeout_ms=300); eq((r["stdout"], sleeps()), ("a", []))
    if py:
        vm.put(1); vm.cell("import threading, time; t = threading.Thread(target=time.sleep, args=(1000,), daemon=True); t.start()", running=True); r = vm.cell("print(1)", code=125, running=True, forked=True); assert "single-threaded" in r["stderr"]; eq(vm.say(), "1")


@test()
def when_the_interpreter_ends(vm):
    # By its own doing, during a cell: the status is that of the process, and the next cell starts a new one.
    for src, code in {"shell": (("exit 0", 0), ("exit 9", 9), ("exec sh -c 'printf new; exit 8'", 8), ("kill -9 $$", 137), ("exec 1>&- 2>&-; exit 3", 3)),
                      "python": (("import os; os._exit(9)", 9), ("import os; os._exit(0)", 125), ("import os; os.kill(os.getpid(), 9)", 137), ("import os; os.execvp('sh', ['sh', '-c', 'printf new; exit 8'])", 8), ("import os; os.close(3)", 1)),
                      "javascript": (("process.exit(9)", 9), ("process.exit(0)", 125), ("process.kill(process.pid, 'SIGKILL'); for (;;);", 137), ("new Promise(() => {})", 125))}[vm.lang]:
        vm.put(1); r = vm.cell(src, code=code, running=False); assert "printf new" not in src or r["stdout"] == "new", r; assert code != 125 or "ended before the cell did" in r["stderr"], r
    if vm.lang == "shell": # also when a trap ends it with status 0, which may wait for the next cell
        vm.cell("trap 'exit 0' TERM; echo $$ > pid", running=True); vm.sh("kill $(cat pid); sleep .1"); r = vm.cell("echo x > ran", code=125, running=False); assert "not evaluated" in r["stderr"], r; vm.sh("test ! -e ran")
    # Between two cells: the next one is told so, once, and is not evaluated.
    vm.put(1); vm.sh("kill -9 -1"); r = vm.cell(FILE[vm.lang].format("ran", "x"), code=125, running=False); assert "state is gone" in r["stderr"], r; vm.sh("test ! -e ran"); vm.put(2); eq(vm.say(), "2")
    # Answers that no interpreter of ours gives end it.
    for lie in {"shell": (), "python": ("import os; os.write(3, b'xx')", "import os; os.write(3, b'0' * 5000)"), "javascript": ("require('fs').writeSync(3, 'xx')", "require('fs').writeSync(3, 'x'.repeat(5000))")}[vm.lang]:
        vm.put(1); r = vm.ok(vm.lang, source=lie); assert r["running"] is False and r["code"] == 125 and "protocol" in r["stderr"], r
    vm.put(4); eq(vm.say(), "4")


@test(only=("shell",))
def a_syntax_error_changes_nothing(vm):
    vm.cell("v=1; f() { printf f; }; sleep 1000 & cd /tmp; echo $$ > /workspace/pid", running=True)
    for bad in ("if", "x=2; fi", "echo 'open", "f() {", "for", "echo $(", "v=1\n((\n"):
        for forked in (False, True): r = vm.ok("shell", source=bad, forked=forked); assert r["code"] and r["running"] and not r["timed_out"] and r["stderr"], (bad, r); eq(vm.out("printf %s $v; f; pwd; echo $$ | cmp - /workspace/pid"), "1f/tmp\n")
        r = vm("run_steps", steps=[{"op": "shell", "source": bad}, {"op": "shell", "source": "echo $v"}], stop_on_error=False, atomic=False); eq((r["ok"], r["results"][0]["running"], r["results"][1]["stdout"]), (False, True, "1\n"))
    vm.cell("return 7", code=7, running=True); vm.cell("exit 7", code=7, running=False)


@test()
def one_interpreter(vm):
    other = "python" if vm.lang != "python" else "shell"; vm.put(1)
    r = vm.no(other, source="1"); eq((r["running"], vm.lang in r["error"], r["errno"]), (True, True, 16)); eq(vm.say(), "1")
    r = vm("run_steps", steps=[{"op": "write", "path": "w", "data": "x"}, {"op": other, "source": "1"}], atomic=False); eq((r["ok"], r["code"], r["results"][1]["running"], vm.lang + " interpreter is running" in r["results"][1]["stderr"]), (False, 1, True, True)); eq(vm.say(), "1")
    vm.ok("cell_close"); r = vm.ok(other, source="1" if other == "python" else "echo ok")
    if other == "python" and vm.image != "ubuntu" and vm.image != "node": eq((r["code"], r["running"], r["stderr"]), (127, False, "bloodbox: python3: not found\n")) # and nothing stays
    vm.ok("cell_close"); vm.put(2); eq(vm.say(), "2")
    for i in range(1, 9): vm.ok("process_start", process=i, cmd="exec cat") # apart from the eight slots
    vm.ok("cell_close"); vm.put(3); eq(len(vm.ok("processes")["processes"]), 8); eq(vm.say(), "3")
    for i in range(1, 9): vm.ok("process_close", process=i)
    eq(vm.say(), "3"); vm.ok("cell_close"); vm.sh("test $(ls /proc | grep -c '^[0-9]') -gt 1"); eq(vm.ok("processes")["processes"], [])


@test("--checkpoints")
def steps_and_rollback(vm):
    L = vm.lang; S = lambda src, **k: {"op": L, "source": src, **k}; say, W = S(SAY[L]), lambda d: {"op": "write", "path": "f", "data": d}; vm.put(1)
    r = vm.ok("run_steps", steps=[W("a"), S(PUT[L].format(2)), say, {"op": "exec", "cmd": "cat f"}, {"op": "read", "path": "f"}]); eq(([x["stdout"] for x in r["results"]], [x.get("running") for x in r["results"]]), (["", "", "2", "a", "a"], [None, True, True, None, None])); eq(vm.say(), "2")
    # Rolled back with files, variables, and the interpreter itself, whatever happened to it.
    for last in (S(END[L].format(5)), {"op": "exec", "cmd": "exit 5"}, S(NAP[L])):
        for middle in ({"op": "cell_close"}, S(PUT[L].format(9)), {"op": "exec", "cmd": "kill -9 -1"}):
            r = vm("run_steps", steps=[W("b"), S(PUT[L].format(3)), say, middle, last], timeout_ms=600); eq((r["ok"], r["rolled_back"], r["results"][2]["stdout"]), (False, True, "3")); eq((vm.say(), vm.sh("cat f")), ("2", "a")) # the old interpreter goes on
            if middle["op"] == "cell_close": eq(r["results"][3]["running"], False)
    r = vm.ok("run_steps", steps=[S(PUT[L].format(4)), say, {"op": "cell_close"}], dry_run=True); eq((r["rolled_back"], r["results"][1]["stdout"]), (True, "4")); eq(vm.say(), "2")
    r = vm.ok("run_steps", steps=[S(PUT[L].format("'abcdefgh'")), say, S(SAY[L].replace("$v", "$v$v") if L == "shell" else SAY[L])], limit=5, capture="head_tail", base64=True); eq((base64.b64decode(r["results"][1]["stdout"]), r["results"][1]["stdout_split"], r["results"][1]["stdout_total_bytes"]), (b"abfgh", 2, 8))
    r = vm("run_steps", steps=[S(PUT[L].format(6)), S(NAP[L]), say], atomic=False, timeout_ms=600, stop_on_error=False); eq((r["timed_out"], [x["code"] for x in r["results"]], r["results"][1]["running"]), (True, [0, 124], False))
    if L != "javascript": vm.put(7); r = vm.ok("run_steps", steps=[S(PUT[L].format(8) + "\n" + SAY[L], forked=True), say]); eq([x["stdout"] for x in r["results"]], ["8", "7"])


@test("--checkpoints")
def trials(vm):
    L = vm.lang; vm.put(1); vm.cell(FILE[L].format("f", "old"), running=True); T = lambda src, **kw: vm.cell(src, trial=True, **kw)
    for _ in range(2):
        eq(T(PUT[L].format(2) + "\n" + FILE[L].format("f", "new") + "\n" + SAY[L], running=True)["stdout"], "2"); eq((vm.say(), vm.sh("cat f")), ("1", "old"))
        T(NAP[L], code=124, running=False, timeout_ms=400); eq(vm.say(), "1"); T({"shell": "exit 6", "python": "import os; os._exit(6)", "javascript": "process.exit(6)"}[L], code=6, running=False); eq(vm.say(), "1")
    r = vm.ok("trial", language="exec", cmd="kill -9 -1"); eq(vm.say(), "1"); vm.ok("mark"); vm.put(5); vm.cell(FILE[L].format("f", "later"), running=True)
    eq(T(SAY[L], to_mark=True)["stdout"], "5"); eq((vm.say(), vm.sh("cat f")), ("1", "old")); vm.put(6); eq(T(SAY[L])["stdout"], "6"); eq(vm.say(), "6"); vm.ok("rewind"); eq(vm.say(), "1"); vm.ok("unmark")
    other = "python" if L != "python" else "shell"; r = vm("trial", language=other, source="1"); eq((r["ok"], r["running"], "rewind_us" in r), (False, True, True)); eq(vm.say(), "1")
    vm.ok("cell_close"); eq(T(PUT[L].format(3) + "\n" + SAY[L])["stdout"], "3"); eq(vm.ok("cell_close")["running"], False); vm.put(9); eq(vm.say(), "9") # one that starts and ends in the trial


@test("--checkpoints")
def checkpoints_contain_it(vm):
    L = vm.lang; vm.put(1); vm.ok("mark"); vm.ok("mark", name="two"); vm.put(2); vm.ok("rewind", name="two"); eq(vm.say(), "1"); vm.ok("cell_close"); vm.ok("rewind"); eq(vm.say(), "1"); name = f"cells-{os.getpid()}-{random.getrandbits(40)}"
    late = {"shell": "sleep 1000 &", "python": "import random; random.seed(5)", "javascript": "globalThis.big = 'x'.repeat(1e6); 0"}[L]; vm.cell(late, running=True); vm.ok("snapshot", name=name)
    try:
        vm.put(3); vm.sh("kill -9 -1"); vm.ok("restore", name=name); eq(vm.say(), "1"); vm.ok("cell_close"); vm.ok("restore", name=name); eq(vm.say(), "1")
        boxes = [Box(vm.image, "--checkpoints", "--from", name) for _ in range(3)]
        try:
            for i, b in enumerate(boxes): b.put(10 + i)
            for i, b in enumerate(boxes): eq(b.say(), str(10 + i)); b.ok("rewind"); eq(b.say(), "1"); b.ok("cell_close")
        finally:
            for b in boxes: b.__exit__(None)
        eq(vm.say(), "1")
    finally: vm.ok("delete", name=name)


@test()
def nothing_is_reinterpreted(vm):
    L = vm.lang; good = FILE[L].format("ran", "x"); bad = [{}, {"source": 1}, {"source": ["x"]}, {"source": None}, {"source": good, "cmd": "true"}, {"source": good, "cwd": "/tmp"}, {"source": good, "env": {"A": "b"}}, {"source": good, "stdin": "x"}, {"source": good, "language": L}, {"source": good, "to_mark": False}, {"source": good, "extra": None},
        {"source": good, "forked": 1}, {"source": good, "forked": "true"}, {"source": good, "capture": "middle"}, {"source": good, "base64": 1}, {"source": good, "limit": -1}, {"source": good, "limit": (8 << 20) + 1}, {"source": good, "timeout_ms": 0}, {"source": good, "timeout_ms": "1"}, {"source": good, "atomic": True}] + ([{"source": good, "forked": True}] if L == "javascript" else [{"source": good + "\0"}] if L == "shell" else [])
    for kw in bad: vm.no(L, **kw)
    first = {"op": "write", "path": "ran", "data": "x"}
    steps = [{"op": L}, {"op": L, "source": 1}, {"op": L, "source": good, "timeout_ms": 5}, {"op": L, "source": good, "limit": 5}, {"op": L, "source": good, "cmd": "x"}, {"op": L, "source": good, "forked": 1}, {"op": L, "source": good, "language": L}, {"op": L.upper(), "source": good}, {"op": "exec", "source": good}, {"op": "cell_close", "source": "x"}, {"op": "cell_close", "forked": False}, {"op": "trial", "language": L, "source": good}, {"op": "javascript", "source": "1", "forked": False}, {"op": "shell", "source": "a\0b"}, {"op": L, "source": "#" * 262144}]
    for s in steps:
        for atomic in (True, False): r = vm.no("run_steps", steps=[first, s], atomic=atomic); assert "results" not in r and "steps[1]" in r["error"] or "256 KiB" in r["error"], r
    vm.no("cell_close", source="x"); vm.no("cell_close", language=L); vm.no("trial", language=L, source=good); vm.sh("test ! -e ran; ls -A | wc -l | grep -qx 0"); eq(vm.ok("info")["resident_cells"], True)


@alone
def trial_languages():
    with Box("alpine", "--checkpoints") as vm:
        for kw in ({}, {"language": "ruby", "source": "1"}, {"language": 1, "source": "1"}, {"language": "shell"}, {"language": "shell", "cmd": "touch x"}, {"language": "shell", "source": "touch x", "cmd": "touch x"}, {"language": "shell", "source": "touch x", "forked": True}, {"language": "shell", "source": "touch x", "cwd": "a"}, {"language": "exec", "source": "touch x"},
                   {"language": "shell\0", "source": "touch x"}, {"language": "javascript", "source": "1", "forked": False}, {"language": "shell", "source": "touch x", "to_mark": 1}, {"language": "shell", "source": "touch x", "to_mark": True}): vm.no("trial", **kw)
        vm.sh("test ! -e x")


@alone
def a_persistent_disk():
    with tempfile.TemporaryDirectory(dir=TOP / "build") as d:
        with Box("alpine", "--disk", f"{d}/disk") as vm: vm.cell("v=1; echo kept > f; while :; do echo x >> g; sleep .01; done &", running=True); vm.cell("sleep .1", running=True)
        with Box("alpine", "--disk", f"{d}/disk") as vm: eq(vm.sh("cat f; test -s g"), "kept\n"); eq(vm.out('echo "$v-"'), "-\n")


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
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests on {', '.join(HAVE)}, {bad} failed"); sys.exit(bool(bad))


main()
