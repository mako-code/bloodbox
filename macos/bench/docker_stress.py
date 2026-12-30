#!/usr/bin/env python3
"""Random work with containers against a model of what must be there: python3 -I bench/docker_stress.py [SECONDS] [WORKERS] [OUT.json]
Each worker has a VM of the Docker profile with a container that writes a volume, and runs, builds, removes, saves, goes back, branches and is killed at random."""
import array, collections, concurrent.futures as cf, json, os, pathlib, random, signal, socket, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
SECONDS, WORKERS = float(sys.argv[1]) if len(sys.argv) > 1 else 45, int(sys.argv[2]) if len(sys.argv) > 2 else 6
STATE = "docker exec keep sh -c 'cat /d/v; cat /own' && docker images --format '{{.Repository}}' | grep '^im' | sort | tr '\\n' ' '; echo; docker ps -a --format '{{.Names}}' | grep '^co' | sort | tr '\\n' ' '; echo"
count = collections.Counter()


class VM:
    def __init__(self, *opts, fds=()):
        self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--docker", "--checkpoints", *opts, "docker"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()]); end.close()
        count["VMs"] += 1
    def __call__(self, op, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"], (op, kw, r); return r
    def sh(self, cmd):
        r = self("exec", cmd=cmd, timeout_ms=60000); assert not r["code"], (cmd, r); return r["stdout"]
    def template(self):
        n = self("template")["fd_count"]; ctl = self.sock.recvmsg(16, socket.CMSG_SPACE(64))[1]; fds = list(array.array("i", b"".join(c[2] for c in ctl))); assert len(fds) == n; return fds
    def end(self, kill=False):
        if kill: self.p.send_signal(signal.SIGKILL); count["killed"] += 1
        else: self.p.stdin.close()
        self.p.wait(30); self.p.stdout.close(); self.sock.close()


def check(vm, m): # the model: what the volume and the container's own layer hold, which images and containers there are
    want = f"{m['v']}\n{m['own']}\n{''.join(i + ' ' for i in sorted(m['im']))}\n{''.join(c + ' ' for c in sorted(m['co']))}\n"
    got = vm.sh(STATE); assert got == want, (got, want); count["checks"] += 1


def change(vm, m, r, n):
    what = r.choice(("volume", "own", "build", "run", "remove", "exit", "parallel"))
    if what == "volume": vm.sh(f"docker run --rm -v vol:/d alpine sh -c 'echo {n} >/d/v'"); m["v"] = n
    elif what == "own": vm.sh(f"docker exec keep sh -c 'echo {n} >/own'"); m["own"] = n
    elif what == "build":
        i = f"im{r.randrange(4)}"; vm.sh(f"printf 'FROM alpine\\nRUN echo {n} >/t; seq {n % 5000 + 1} >/u\\n' | docker build -q -t {i} - && test $(docker run --rm {i} cat /t) = {n}"); m["im"] = m["im"] | {i}
    elif what == "run":
        c = f"co{r.randrange(4)}"
        if c not in m["co"]: vm.sh(f"docker run -d --name {c} alpine sleep 1000 && docker exec {c} true"); m["co"] = m["co"] | {c}
    elif what == "remove" and m["co"]: c = r.choice(sorted(m["co"])); vm.sh(f"docker rm -f {c}"); m["co"] = m["co"] - {c}
    elif what == "exit": x = r.randrange(1, 100); got = vm("exec", cmd=f"docker run --rm alpine sh -c 'exit {x}'")["code"]; assert got == x, (got, x)
    elif what == "parallel": vm.sh("for i in 1 2 3; do docker run --rm alpine true & done; wait")
    count[what] += 1


def worker(seed):
    r, end, n = random.Random(seed), T0 + SECONDS, seed * 1000000
    while time.time() < end:
        vm = VM(*r.choice((["--snapshot"], ["--snapshot"], ["--cpus", "4"], ["--cpus", "2", "--mem", "768"]))); m = {"v": 0, "own": 0, "im": frozenset(), "co": frozenset()}
        vm.sh("docker volume create vol && docker run --rm -v vol:/d alpine sh -c 'echo 0 >/d/v' && docker run -d --name keep -v vol:/d alpine sleep 100000 && docker exec keep sh -c 'echo 0 >/own'")
        stack, kids = [], []
        for _ in range(r.randrange(8, 40)):
            if time.time() > end: break
            n += 1; x = r.random(); t = time.perf_counter()
            if x < .45: change(vm, m, r, n)
            elif x < .6 and len(stack) < 6: stack.append((vm("savepoint")["ticket"], dict(m))); count["savepoints"] += 1
            elif x < .75 and stack:
                for _ in range(r.randrange(1, len(stack) + 1)): ticket, m = stack.pop(); vm("rollback", ticket=ticket); count["rollbacks"] += 1
                check(vm, m)
            elif x < .8 and stack: vm("release", ticket=stack.pop()[0]); count["releases"] += 1
            elif x < .86:
                fds = vm.template(); kid, mine = VM(fds=fds), dict(m); count["branches"] += 1
                for fd in fds: os.close(fd)
                check(kid, mine); n += 1; change(kid, mine, r, n); check(kid, mine); kids.append((kid, mine))
            elif x < .92 and kids: kid, mine = kids.pop(r.randrange(len(kids))); check(kid, mine); kid.end(r.random() < .5)
            else: vm("trial", language="exec", cmd="docker rm -f keep; docker volume rm -f vol; docker rmi -f $(docker images -q)", timeout_ms=60000); count["trials"] += 1; check(vm, m)
        check(vm, m)
        for kid, mine in kids: check(kid, mine); kid.end(r.random() < .5)
        if r.random() < .3 and stack: vm.p.stdin.write(b'{"op":"rollback","ticket":%d}\n' % stack[-1][0]); vm.p.stdin.flush(); vm.end(True)
        else: vm.end(r.random() < .3)


before, T0 = set(os.listdir(TOP / "build/tmp")), time.time()
with cf.ThreadPoolExecutor(WORKERS) as ex: list(ex.map(worker, range(1, WORKERS + 1)))
left = set(os.listdir(TOP / "build/tmp")) - before; assert not left, left
out = {"seconds": round(time.time() - T0, 1), "workers": WORKERS, "differences": 0, "files_left": 0, **dict(sorted(count.items()))}
print(json.dumps(out))
if len(sys.argv) > 3: pathlib.Path(sys.argv[3]).write_text(json.dumps(out, indent=1) + "\n")
