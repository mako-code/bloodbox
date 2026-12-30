#!/usr/bin/env python3
"""A growing and shrinking tree of branches: python3 -I bench/template_stress.py [SECONDS] [OUT.json]

Per image and CPU count, all at the same time, up to six VMs that make templates of themselves and start as branches of any template that is still
held. Every VM has files, a file in memory, and a counter and an echo as live processes, and a model of all of it on the host. A template keeps a copy
of the model of its moment, a branch starts with it. In between: trials that succeed, fail, time out and kill everything, commands, marks and rewinds,
with and without a mark, named snapshots, VMs that end in order or with SIGKILL, also while they make a template, and templates that are closed while branches run on."""
import array, base64, collections, concurrent.futures as cf, copy, hashlib, json, os, pathlib, random, socket, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
SECONDS, OUT = float(sys.argv[1]) if len(sys.argv) > 1 else 45, sys.argv[2] if len(sys.argv) > 2 else None
COUNT = b"".join(b"%d\n" % i for i in range(4_000_000))


class VM:
    def __init__(self, image, model, *opts, fds=()):
        self.model, self.origin, self.marks = model, None if model is None else copy.deepcopy(model), {}
        self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        opts += ("--from-template", ",".join(map(str, fds))) if fds else ()
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=(*fds, end.fileno())); end.close()

    def __call__(self, op, ok=True, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline())
        assert ok is None or r["ok"] == ok, (op, str(kw)[:200], str(r)[:400]); return r

    def recv(self):
        data, ctl, _, _ = self.sock.recvmsg(8, socket.CMSG_SPACE(28)); assert data == b"T"; return list(array.array("i", ctl[0][2]))

    def end(self, kill=False):
        if kill: self.p.kill()
        self.p.stdin.close(); code = self.p.wait(20); self.p.stdout.close(); self.sock.close(); assert kill or code == 0, code

    def check(self):
        m = self.model; r = self("exec", cmd="cat /tmp/m; ls | sort | tr '\\n' ' '; cat $(ls | sort) /dev/null | sha256sum")
        want = m["ram"] + " ".join([*sorted(m["files"]), ""]) + hashlib.sha256(b"".join(m["files"][f] for f in sorted(m["files"]))).hexdigest() + "  -\n"
        assert r["stdout"] == want, (r["stdout"][-200:], want[-200:])

    def pipes(self, rng):
        m = self.model; r = self("process_io", process=1, base64=True, limit=rng.choice((1, 1000, 65536)), wait_ms=2000); out = base64.b64decode(r["stdout"])
        assert COUNT.startswith(out, m["at"]) and out, (m["at"], out[:40]); m["at"] += len(out)
        data = rng.randbytes(rng.choice((0, 10, 3000))) if len(m["echo"]) < 40000 else b""
        r = self("process_io", process=2, base64=True, stdin=base64.b64encode(data).decode(), stdin_base64=True, limit=rng.choice((1, 100, 65536)), wait_ms=0); out = base64.b64decode(r["stdout"])
        m["echo"] += data[:r["input_bytes"]]; assert m["echo"].startswith(out); m["echo"] = m["echo"][len(out):]


def tree(image, cpus):
    rng, n, names, templates = random.Random(f"{image}{cpus}{os.getpid()}"), collections.Counter(), 0, []
    first = VM(image, {"files": {}, "ram": "", "at": 0, "echo": b""}, "--cpus", str(cpus), "--mem", "256"); vms = [first]; first.origin = None
    first("exec", cmd=": > /tmp/m"); first("process_start", process=1, cmd="awk 'BEGIN { for (i = 0; ; i++) print i }'"); first("process_start", process=2, argv=["cat"]); end, held = time.monotonic() + SECONDS, []
    try:
        while time.monotonic() < end:
            vm = rng.choice(vms); m = vm.model; names += 1
            kind = rng.choices(("write", "delete", "ram", "pipes", "trial", "to_mark", "mark", "rewind", "template", "branch", "close", "check", "named", "stop", "crash", "end"), (14, 3, 5, 16, 14, 4, 5, 9, 6, 8, 3, 8, 1, 2, 2, 1))[0]
            if kind == "write": f = f"f{rng.randrange(8)}"; data = rng.randbytes(rng.choice((10, 5000, 900000))); vm("write", path=f, content=base64.b64encode(data).decode(), encoding="base64"); m["files"][f] = data
            elif kind == "delete" and m["files"]: f = rng.choice(sorted(m["files"])); vm("exec", cmd=f"rm {f}; sync"); del m["files"][f]
            elif kind == "ram": vm("exec", cmd=f"echo {names} >> /tmp/m"); m["ram"] += f"{names}\n"
            elif kind == "pipes": vm.pipes(rng)
            elif kind in ("trial", "to_mark"):
                cmd, code = rng.choice((("rm -f f*; echo x > new; echo x > /tmp/m; sync", 0), ("kill -9 -1; exit 7", 7), ("setsid sleep 100 & head -c 3000000 /dev/zero > z; exit 3", 3), ("sleep 100", 124)))
                if kind == "to_mark" and "mark" not in vm.marks: vm("trial", ok=False, language="exec", cmd=cmd, to_mark=True); continue
                r = vm("trial", language="exec", cmd=cmd, timeout_ms=5000 if code != 124 else 20, to_mark=kind == "to_mark"); assert r["code"] == code and r["rewind_us"] > 0, r
                if kind == "to_mark": vm.model = copy.deepcopy(vm.marks["mark"])
            elif kind == "mark" and len(vm.marks) < 3:
                name = rng.choice(("mark", f"m{names}"))
                if name not in vm.marks: vm("mark", **({} if name == "mark" else {"name": name})); vm.marks[name] = copy.deepcopy(m)
            elif kind == "rewind":
                name = rng.choice((None, *vm.marks)); to = vm.marks.get(name or "mark", vm.origin if name is None else None)
                if to is None: vm("rewind", ok=False); continue
                vm("rewind", **({} if name in (None, "mark") else {"name": name})); vm.model = copy.deepcopy(to)
                if name and rng.random() < .5: vm("unmark", name=name); del vm.marks[name]
            elif kind == "template" and len(templates) < 5: assert vm("template")["fd_count"] == len(fds := vm.recv()); templates.append((fds, copy.deepcopy(m)))
            elif kind == "branch" and templates and len(vms) < 6: fds, model = rng.choice(templates); vms.append(VM(image, copy.deepcopy(model), fds=fds)); vms[-1].check()
            elif kind == "close" and templates: [os.close(fd) for fd in templates.pop(rng.randrange(len(templates)))[0]]
            elif kind == "check": vm.check()
            elif kind == "named": # rewind without a mark goes to this snapshot from now on, until it is deleted
                name = f"ts-{os.getpid()}-{cpus}-{names}"; held.append(name); vm("snapshot", name=name); vm("exec", cmd="echo gone > gone"); vm("restore", name=name); vm.check(); vm("exec", cmd="echo gone > gone")
                if "mark" not in vm.marks: vm("rewind"); vm.check()
                else: vm("exec", cmd="rm gone")
                vm("delete", name=name); held.remove(name); vm.origin = None
            elif kind == "stop" and len(vms) > 1: vm.check(); vm.end(); vms.remove(vm)
            elif kind == "crash" and len(vms) > 1:
                vm.p.stdin.write(b'{"op":"template"}\n'); vm.p.stdin.flush(); time.sleep(rng.random() * .008); vm.p.kill(); vm.p.wait(); vm.sock.settimeout(.2)
                try: templates.append((vm.recv(), copy.deepcopy(m))); n["template survived its VM"] += 1
                except (TimeoutError, ConnectionError): n["no template from a killed VM"] += 1
                vm.end(True); vms.remove(vm)
            elif kind == "end" and templates and len(vms) > 1: # all VMs at once; the templates live on
                [v.end(rng.random() < .3) for v in vms]; fds, model = rng.choice(templates); vms = [VM(image, copy.deepcopy(model), fds=fds)]; vms[0].check()
            else: continue
            n[kind] += 1
        [v.check() for v in vms]
    except Exception as e: return f"{image} {cpus} vCPU", dict(n), f"{type(e).__name__}: {e}"
    finally:
        for v in vms:
            try: v.end(True)
            except Exception: pass
        [os.close(fd) for fds, _ in templates for fd in fds]; [subprocess.run([BB, "delete", image, x], capture_output=True) for x in held]
    return f"{image} {cpus} vCPU", {"steps": sum(n.values()), **dict(sorted(n.items()))}, None


before = set(os.listdir(TOP / "build/tmp"))
with cf.ThreadPoolExecutor(4) as ex: rows = list(ex.map(lambda a: tree(*a), [(i, c) for i in ("alpine", "ubuntu") for c in (1, 4)]))
for name, result, err in rows: print("FAIL" if err else "ok  ", name, json.dumps(result), (err or "")[:600])
time.sleep(.3); left = {f for f in set(os.listdir(TOP / "build/tmp")) - before if f.startswith("ck.")}; print("left in build/tmp:", len(left))
if OUT: pathlib.Path(OUT).write_text(json.dumps({"seconds": SECONDS, **{n: r for n, r, _ in rows}, "files_left": len(left)}, indent=1) + "\n")
sys.exit(any(e for *_, e in rows) or bool(left))
