#!/usr/bin/env python3
"""What the Docker profile costs: python3 -I bench/docker.py [engine] [work] [memory] [OUT.json]     without a part, all of them, about 4 minutes
Needs the engine with two more images, scripts/setup-docker.sh python gcc, and for the comparison the images python and gcc themselves (make dev-images).
The same work is done in a container and directly in an ordinary VM of the same image and size. Memory is what macOS charges the process of each VM: pages of a snapshot
or template that it has only read are shared and not in it, and a page that both the guest and the VMM have touched counts twice."""
import array, json, os, pathlib, random, socket, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent
BB = str(TOP / "build/bloodbox")
now, R = time.perf_counter, {}


class VM:
    def __init__(self, image, *opts, fds=()):
        self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        if image == "docker": opts += ("--docker",)
        if fds: opts += ("--from-template", ",".join(map(str, fds)))
        self.p = subprocess.Popen([BB, "serve", "--checkpoints", *opts, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()]); end.close()
    def __call__(self, op, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def sh(self, cmd): return self("exec", cmd=cmd, timeout_ms=120000)["stdout"]
    def template(self): self("template"); return list(array.array("i", b"".join(c[2] for c in self.sock.recvmsg(16, socket.CMSG_SPACE(64))[1])))
    def close(self): self.p.stdin.close(); self.p.wait(); self.p.stdout.close(); self.sock.close()


def cpu(vm): m, s = subprocess.run(["ps", "-o", "cputime=", "-p", str(vm.p.pid)], capture_output=True, text=True).stdout.strip().rsplit(":", 1); return int(m.split(":")[-1]) * 60 + float(s)
def times(f, n):
    x = []
    for _ in range(n): t = now(); f(); x.append((now() - t) * 1e3)
    x.sort(); return {"n": n, "p50": round(x[n // 2], 2), "p95": round(x[min(n - 1, int(n * .95))], 2)}


def engine(name, *opts):
    r = R[name] = {}
    def first():
        vm = VM("docker", *opts); vm.sh("docker version"); vm.close()
    r["process start to `docker version` done"] = times(first, 10); vm = VM("docker", *opts); run = lambda *a: (lambda: vm.sh(" ".join(a)))
    r["first docker run --rm alpine true"] = times(run("docker run --rm alpine true"), 1); r["docker run --rm alpine true"] = times(run("docker run --rm alpine true"), 40); r["the same with --network none"] = times(run("docker run --rm --network none alpine true"), 40)
    r["8 at once"] = times(run("for i in 1 2 3 4 5 6 7 8; do docker run --rm alpine true & done; wait"), 10); r["exec of true, no container"] = times(run("true"), 100)
    c0, t0 = cpu(vm), 60; [vm.sh("docker run --rm alpine true") for _ in range(t0)]; r["VMM CPU per docker run, ms"] = round((cpu(vm) - c0) / t0 * 1e3, 1)
    vm.sh("mkdir b; seq 1000 >b/f; docker run -d --name keep alpine sleep 100000"); r["docker exec true"] = times(run("docker exec keep true"), 40); k = iter(range(10**6))
    r["docker build, 2 steps, nothing cached"] = times(lambda: vm.sh(f"printf 'FROM alpine\\nCOPY f /f\\nRUN echo {next(k)}{random.random()} >/n && sort /f >/g\\n' >b/Dockerfile; docker build -q -t t b"), 15); r["the same, all cached"] = times(run("docker build -q -t t b"), 15)
    def back(work):
        t = vm("savepoint")["ticket"]; vm.sh(work); vm("rollback", ticket=t)
    r["savepoint, docker exec, rollback"] = times(lambda: back("docker exec keep touch /x"), 20); r["savepoint, docker run, rollback"] = times(lambda: back("docker run --name xx alpine true"), 20); fds = []
    r["savepoint and release"] = times(lambda: vm("release", ticket=vm("savepoint")["ticket"]), 40)
    r["template"] = times(lambda: fds.append(vm.template()), 8); [os.close(f) for t in fds[1:] for f in t]
    def branch(): b = VM("docker", fds=fds[0]); b.sh("docker exec keep true"); b.close()
    r["branch of it, up to a docker exec in the running container"] = times(branch, 10); [os.close(f) for f in fds[0]]; time.sleep(4); c0 = cpu(vm); time.sleep(8); r["idle CPU, percent of a core"] = round((cpu(vm) - c0) / 8 * 100, 2); vm.close()


PROJECT = r"""mkdir -p p && cd p && for i in $(seq 1 32); do awk -v n=$i 'BEGIN { print "#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>"; for (i = 0; i < 150; i++) printf "int f%d_%d(int a, char *s) { int t = 0; for (int i = 0; i < a; i++) { t += (a * %d + i) %% 7; if (s && strlen(s) > t) t ^= atoi(s); } return t; }\n", n, i, i }' >m$i.c; done; echo 'int main(void) { return 0; }' >main.c
printf 'all: $(patsubst %%.c,%%.o,$(wildcard *.c))\n\tcc -o prog $^\n%%.o: %%.c\n\tcc -O2 -c $< -o $@\nclean:\n\trm -f *.o prog\n' >Makefile; sync"""
PY = "import json,hashlib,time; d=[{'i':i,'s':str(i)*5} for i in range(120000)]; x=json.loads(json.dumps(d)); print(hashlib.sha256(repr(sorted(x,key=lambda r:r['s'])).encode()).hexdigest())"
FILES = "import os,shutil; os.makedirs('t'); [open(f't/{i}','w').write('x'*3000) for i in range(6000)]; n=sum(len(open(f't/{i}').read()) for i in range(6000)); shutil.rmtree('t'); assert n==18000000"
BIG = "import os; b=os.urandom(1<<20); f=open('big','wb'); [f.write(b) for _ in range(256)]; f.flush(); os.fsync(f.fileno()); f.close(); os.unlink('big')"


def work():
    """Pairs, in turns: directly in an ordinary VM of the image, and in a container of it."""
    size = ("--cpus", "4", "--mem", "2048"); plain = {i: VM(i, *size) for i in ("gcc", "python")}; d = VM("docker", *size); T = {}
    for vm in (plain["gcc"], d): vm.sh(PROJECT)
    for i in ("gcc", "python"): d.sh(f"docker run -d --name {i} -u 1000 -v /workspace:/workspace -w /workspace {i} sleep 100000"); d.sh(f"docker exec -u 0 {i} sh -c 'mkdir /own; chown 1000 /own'")
    q = lambda s: "'" + s.replace("'", "'\\''") + "'"
    jobs = {"C project, 33 files, make -j4": ("gcc", "cd /workspace/p && make -s clean && make -s -j4", None), "python: JSON, sort, hash": ("python", f"python3 -c {q(PY)}", None), "python: 6000 small files, volume": ("python", f"cd /workspace && python3 -c {q(FILES)}", None),
            "python: 6000 small files, layer of the container": ("python", f"cd /workspace && python3 -c {q(FILES)}", f"cd /own && python3 -c {q(FILES)}"), "python: 256 MiB written and synced, layer of the container": ("python", f"cd /workspace && python3 -c {q(BIG)}", f"cd /own && python3 -c {q(BIG)}"), "sh -c true": ("python", "true", None)}
    for n in range(6):
        for name, (image, here, there) in jobs.items():
            def direct(): plain[image].sh(here)
            def inside(): d.sh(f"docker exec {image} sh -c {q(there or here)}")
            for k, f in random.sample([("directly", direct), ("docker exec", inside)], 2):
                t = now(); f(); n and T.setdefault(name, {}).setdefault(k, []).append((now() - t) * 1e3)
    R["the same work, 4 vCPUs, 2 GiB, median ms"] = {w: {k: round(statistics.median(v), 2) for k, v in x.items()} for w, x in T.items()}
    d.sh("cd p && rm -f *.o prog && printf 'FROM gcc AS b\\nCOPY . /p\\nARG N\\nRUN cd /p && make -s -j4\\nFROM alpine\\nCOPY --from=b /p/prog /prog\\n' >Dockerfile")
    R["docker build of the C project in two stages"] = times(lambda: d.sh(f"docker build -q --build-arg N={random.random()} -t c p"), 5); [vm.close() for vm in (*plain.values(), d)]


def memory(n=5):
    start = "for i in 1 2 3 4 5; do docker run -d alpine sleep 100000 & done; wait"; vm = VM("docker", "--snapshot"); vm.sh(start); fds = vm.template(); r = R["MiB charged per VM"] = {}
    ways = {"alpine from its snapshot, for comparison": (lambda: VM("alpine", "--snapshot"), "true"), "engine from the snapshot": (lambda: VM("docker", "--snapshot"), "docker version"), "engine, cold boot": (lambda: VM("docker"), "docker version"),
            "engine from the snapshot, 5 containers": (lambda: VM("docker", "--snapshot"), start), "branch of a VM with 5 containers": (lambda: VM("docker", fds=fds), "docker ps")}
    size = lambda vs: round(statistics.median(v("info")["host_footprint_bytes"] for v in vs) / 2**20, 1)
    for w, (make, cmd) in ways.items(): vs = [make() for _ in range(n)]; [v.sh(cmd) for v in vs]; a = size(vs); time.sleep(6); r[w] = {"after its command": a, "idle for 6 s": size(vs)}; [v.close() for v in vs]
    vm.close()


def main():
    random.seed(4); R.update({"date": time.strftime("%Y-%m-%d"), "bloodbox": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1)})
    parts = [a for a in sys.argv[1:] if a in ("engine", "work", "memory")] or ["engine", "work", "memory"]; out = [a for a in sys.argv[1:] if a.endswith(".json")]
    if "engine" in parts: engine("prepared snapshot, 1 vCPU, 1 GiB, ms", "--snapshot"); engine("cold boot, 4 vCPUs, 2 GiB, ms", "--cpus", "4", "--mem", "2048")
    if "work" in parts: work()
    if "memory" in parts: memory()
    print(json.dumps(R, indent=1))
    if out: pathlib.Path(out[0]).write_text(json.dumps(R, indent=1) + "\n")


main()
