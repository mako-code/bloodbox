#!/usr/bin/env python3
"""The Docker profile against real VMs and real containers: python3 -I tests/test_docker.py [TEST...]
Needs scripts/setup-docker.sh. Nothing here uses a network or a container engine of the Mac."""
import array, base64, concurrent.futures as cf, itertools, json, os, pathlib, signal, socket, subprocess, sys, tempfile, time, traceback

TOP = pathlib.Path(__file__).resolve().parent.parent
HOME = pathlib.Path(os.environ.get("BLOODBOX_HOME") or TOP / "build")
BB = str(TOP / "build/bloodbox")
RUNS, ids = [], itertools.count(1)


def eq(a, b): assert a == b, f"{a!r:.900} != {b!r:.900}"
def bb(*a, **kw): return subprocess.run([BB, *a], capture_output=True, text=True, timeout=90, **kw)


class Box:
    def __init__(self, *opts, image="docker", docker=True, checkpoints=True, fds=()):
        self.sock, env, give = None, dict(os.environ), list(fds)
        opts = [*(["--docker"] if docker else []), *(["--checkpoints"] if checkpoints else []), *opts]
        if checkpoints:
            self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); self.sock.settimeout(5)
            env["BLOODBOX_TEMPLATE_CHAN_FD"] = str(end.fileno()); give.append(end.fileno())
        if fds: opts += ["--from-template", ",".join(map(str, fds))]
        self.p = subprocess.Popen([BB, "serve", *opts, image], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, pass_fds=give)
        if checkpoints: end.close()
    def __call__(self, op, **kw):
        self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); return json.loads(self.p.stdout.readline())
    def ok(self, op, **kw): r = self(op, **kw); assert r["ok"], (op, str(kw)[:300], r); return r
    def sh(self, cmd, code=0, **kw):
        r = self.ok("exec", cmd=cmd, **{"timeout_ms": 60000, **kw}); assert r["code"] == code, (cmd, r); return r["stdout"]
    def template(self):
        n = self.ok("template")["fd_count"]; _, ctl, _, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(64)); fds = array.array("i", b"".join(c[2] for c in ctl)); eq(len(fds), n); return list(fds)
    def __enter__(self): return self
    def __exit__(self, *a):
        self.p.stdin.close(); rest = self.p.stdout.read(); rc = self.p.wait(60); self.p.stdout.close()
        if self.sock: self.sock.close()
        if not a[0]: eq((rest, rc), (b"", 0))


def test(f): RUNS.append((f.__name__, "", f)); return f
def vms(*kinds): # --snapshot: the prepared one, with 1 vCPU
    def add(f):
        def one(o):
            with Box(*o) as vm: f(vm)
        RUNS.extend((f.__name__, " ".join(o), lambda o=o: one(o)) for o in kinds); return f
    return add
READY, COLD1, COLD4 = ["--snapshot"], ["--cpus", "1"], ["--cpus", "4", "--mem", "2048"]
LAYERS = "docker image inspect -f '{{.RootFS.Layers}}' app"
TICK = "docker run -d --name tick alpine sh -c 'i=0; while :; do i=$((i+1)); echo $i >/m; mv /m /n; sleep 0.01; done' >/dev/null"
WEB = r"""nc -lk -p 80 -e sh -c 'while read l && [ ${#l} -gt 1 ]; do :; done; printf "HTTP/1.0 200 OK\r\n\r\n"; cat /name'"""


@test
def only_on_request():
    """The engine comes with --docker and the image docker together, never with one of them, and other VMs have nothing of it."""
    for args, why in ((["run", "docker", "true"], "use it with --docker"), (["serve", "docker"], "use it with --docker"), (["snapshot", "docker"], "use it with --docker"),
                      (["run", "--snapshot", "docker", "true"], "use it with --docker"), (["run", "--docker", "alpine", "true"], "needs the image docker"), (["run", "--docker", "--snapshot", "ubuntu", "true"], "needs the image docker"),
                      (["run", "--docker", "--mem", "128", "docker", "true"], "256 or more"), (["run", "--docker", "--snapshot", "--mem", "512", "docker", "true"], "a snapshot fixes"), (["images", "--docker"], "is for serve, run and snapshot")):
        r = bb(*args); eq((r.returncode, r.stdout), (125, "")); assert why in r.stderr, (args, r.stderr)
    for image in ("alpine", "ubuntu"):
        with Box(image=image, docker=False) as vm:
            eq(vm.sh("ls /proc/self/ns 2>/dev/null; ls -d /run/docker.sock /sys/class/net/docker0 2>/dev/null; grep -E 'overlay|nft|bridge' /proc/filesystems /proc/net/dev; ls /sys/fs/cgroup"), "cgroup\nmnt\n")
            i = vm.ok("info"); eq(i["docker"], False); assert "guest_docker_engine" not in i
            assert int(i["guest_procs"]) < 100

@test
def checkpoints_keep_the_profile():
    name = f"dk{os.getpid()}"
    with Box("--snapshot") as vm:
        vm.ok("snapshot", name=name); fds = vm.template()
        r = bb("serve", "--from", name, "docker"); eq(r.returncode, 125); assert "use it with --docker" in r.stderr
        # the files of a template do not know their image, so the VM itself has to tell
        r = subprocess.run([BB, "serve", "--checkpoints", "--from-template", ",".join(map(str, fds)), "alpine"], input='{"op":"exec","cmd":"docker ps"}\n', capture_output=True, text=True, pass_fds=fds, timeout=30)
        eq((r.returncode, r.stdout), (125, "")); assert "this VM has a Docker engine" in r.stderr, r.stderr
        with Box(image="alpine", docker=False) as other:
            theirs = other.template()
            r = subprocess.run([BB, "serve", "--docker", "--checkpoints", "--from-template", ",".join(map(str, theirs)), "docker"], input="", capture_output=True, text=True, pass_fds=theirs, timeout=30)
            eq((r.returncode, r.stdout), (125, "")); assert "no Docker engine" in r.stderr, r.stderr
        with Box("--from", name) as kid: kid.sh("docker run --rm alpine true"); eq(kid.ok("info")["guest_docker_engine"], "running")
        with Box(fds=fds) as kid: kid.sh("docker run --rm alpine true")
        for fd in fds + theirs: os.close(fd)
        vm.ok("delete", name=name)

@vms(READY, COLD4)
def commands_stay_unprivileged(vm):
    """Commands are what they are elsewhere. Only the socket of the engine is new, and through it they can be root of this VM."""
    eq(vm.sh("id -u; id -g; id -G; pwd").split(), ["1000", "1000", "1000", "/workspace"])
    eq(vm.sh("grep -E 'CapEff|CapBnd|NoNewPrivs' /proc/self/status | tr -s '\\t0' ' 0'").split(), ["CapEff:", "0", "CapBnd:", "0", "NoNewPrivs:", "1"])
    for bad in ("cat /dev/vda", "echo x >/etc/passwd", "ls /root", "echo x >/sys/fs/cgroup/cgroup.procs", "kill -9 $(pidof dockerd)", "ls /var/lib/docker", "echo x >>/run/engine.log", "echo x >/dev/vport0p1"):
        assert vm.ok("exec", cmd=bad)["code"], bad
    eq(vm.sh("stat -c '%a %u %g' /run/docker.sock"), "660 0 1000\n"); eq(vm.sh("ls /sys/class/net"), "docker0\nlo\n")
    eq(vm.sh("grep -cE '9p|virtiofs|fuse|nfs' /proc/filesystems", 1), "0\n"); eq(vm.sh("ls /dev/vd*"), "/dev/vda\n")
    i = vm.ok("info"); eq((i["docker"], i["guest_docker_engine"], i["network"], i["host_shares"]), (True, "running", False, False))

@vms(READY, COLD4)
def guest_root_stays_in_the_guest(vm):
    """The most a user of this profile can get: every right in the VM. There is still no device, share or network of the Mac."""
    root = "docker run --rm --privileged --network host --pid host -v /:/vm alpine "
    eq(vm.sh(root + "sh -c 'id -u; ls /sys/class/net /sys/block; ls /sys/bus/virtio/devices | wc -l'").split(), ["0", "/sys/block:", "vda", "/sys/class/net:", "docker0", "lo", "3"])
    assert vm.sh(root + "sh -c 'ls /dev/kvm /dev/mem /sys/bus/pci 2>&1; true'").count("No such file") == 3
    eq(vm.sh(root + "sh -c 'ip route show default; wget -T 2 -qO- http://1.1.1.1/ 2>&1; ping -c 1 -W 1 8.8.8.8 2>&1' | grep -ciE 'unreachable'", 0), "2\n")
    eq(vm.sh("docker run --rm alpine sh -c 'wget -T 2 -qO- http://1.1.1.1/ 2>&1; nslookup example.com 2>&1; true' | grep -ciE '^Address: [0-9]|200 OK'", 1), "0\n")
    t = time.time(); vm.sh("docker run --rm alpine wget -qO- http://example.com/ 2>&1", 1); assert time.time() - t < 4 # no name server, and that is noticed soon
    # what the guest does to itself ends its own VM, with an answer
    r = vm("exec", cmd=root + "sh -c 'echo c >/proc/sysrq-trigger; umount -l /vm/proc; kill -9 -1; reboot -f; sleep 1'", timeout_ms=5000)
    assert "ok" in r

@test
def crash_of_a_guest_is_reported():
    with Box("--snapshot") as other:
        p = subprocess.run([BB, "serve", "--docker", "--snapshot", "docker"], input=b'{"op":"exec","cmd":"docker run --rm --privileged --pid host alpine nsenter -t 1 -m -- /sbin/reboot -f; sleep 5","timeout_ms":8000}\n{"op":"ping"}\n', capture_output=True, timeout=60)
        out = [json.loads(l) for l in p.stdout.splitlines()]; assert out and (not out[-1]["ok"] or p.returncode == 0), out
        other.sh("docker run --rm alpine true")

@vms(READY, COLD1, COLD4)
def containers(vm):
    eq(vm.sh("echo in | docker run --rm -i -e A=b -w /tmp alpine sh -c 'cat; echo $A; pwd; hostname | wc -c; exit 3'", 3).split(), ["in", "b", "/tmp", "13"])
    eq(vm.sh("docker run --rm alpine sh -c 'id -u; grep Seccomp: /proc/self/status; test $(ps | wc -l) -le 6; echo $?'").split(), ["0", "Seccomp:", "2", "0"])
    eq(vm.sh("docker run --rm -m 64m --cpus 0.5 --pids-limit 40 alpine cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/cpu.max /sys/fs/cgroup/pids.max").split(), ["67108864", "50000", "100000", "40"])
    eq(vm.sh("docker run --rm --pids-limit 20 alpine sh -c 'for i in $(seq 60); do sleep 1 & done 2>&1; true' | grep -c 'an.t fork'"), "1\n")
    eq(vm.sh("docker run --rm --read-only --cap-drop ALL -u 7:8 alpine sh -c 'id -u; id -g; touch /x 2>&1; true'").splitlines()[:2], ["7", "8"])
    eq(vm.sh("docker run --name mm -m 32m alpine sh -c 'dd if=/dev/zero of=/dev/null bs=64M count=1; echo ran' ; docker inspect -f '{{.State.OOMKilled}}' mm; docker rm mm").split()[-2:], ["true", "mm"])
    # files: a volume, a directory of /workspace, copies in both directions
    eq(vm.sh("docker volume create vol && docker run --rm -v vol:/d alpine sh -c 'seq 1000 >/d/f' && docker run --rm -v vol:/d:ro -v /workspace:/w alpine sh -c 'wc -l </d/f; echo w >/w/new; touch /d/x 2>/dev/null || echo ro'").split(), ["vol", "1000", "ro"])
    eq(vm.ok("read", path="new")["content"], "w\n"); vm.ok("write", path="up/a.txt", content="from the client\n")
    eq(vm.sh("docker create --name cp alpine cat /up/a.txt >/dev/null; docker cp -q up cp:/; docker start -a cp; docker cp -q cp:/up/a.txt back; cat back; docker rm cp"), "from the client\nfrom the client\ncp\n")
    eq(vm.sh("docker ps -aq; docker volume rm vol"), "vol\n")

@vms(READY, COLD4)
def commands_end_and_containers_go_on(vm):
    """Ending a command, by itself or by its timeout, kills exactly what belongs to it. The engine and containers are no part of it."""
    vm.sh(TICK); vm.sh("(sleep 1000 &) ; true")
    r = vm.ok("exec", cmd="docker run --name slow alpine sleep 1000", timeout_ms=1500); eq((r["code"], r["timed_out"]), (124, True))
    eq(sorted(vm.sh("docker ps --format '{{.Names}}'").split()), ["slow", "tick"]); eq(vm.sh("ps -o args | grep -c '^sleep 1000'"), "1\n") # the one in slow
    vm.ok("exec", cmd="kill -9 -1"); eq(vm.ok("info")["guest_docker_engine"], "running")
    a = int(vm.sh("docker exec tick cat /n")); time.sleep(0.3); assert int(vm.sh("docker exec tick cat /n")) > a
    # next to live processes, cells and a terminal
    vm.ok("process_start", process=7, cmd="docker logs -f slow; docker run --rm -i --name cat alpine cat"); time.sleep(0.2); vm.ok("process_signal", process=7, action="kill")
    vm.ok("shell", source="X=$(docker run --rm alpine echo cell)"); eq(vm.ok("shell", source="echo $X")["stdout"], "cell\n"); vm.ok("cell_close")
    out = vm.ok("term_open", cmd="docker run --rm -it alpine sh -c 'tty; read x; echo got $x'", wait_ms=3000)["stdout"]; end = time.time() + 10
    while "/dev/" not in out and time.time() < end: out += vm.ok("term_io", wait_ms=200)["stdout"]
    r = vm.ok("term_io", stdin="yes\n", wait_ms=2000); out += r["stdout"]
    while r["running"] and time.time() < end: r = vm.ok("term_io", wait_ms=200); out += r["stdout"]
    assert "got yes" in out, out
    vm.sh("docker rm -f slow tick"); eq(vm.sh("docker ps -q; ps -o args | grep -c '[s]leep 1000'", 1), "0\n")
    eq(vm.sh("ps -o stat | grep -c Z", 1), "0\n") # containers leave nothing behind

@vms(READY, COLD4)
def networks(vm):
    """Containers find each other by name on a network of their own, and `tcp` of the client reaches a published port."""
    vm.sh("docker network create one >/dev/null; docker network create --internal two >/dev/null")
    for n, net in (("a1", "one"), ("b1", "one"), ("c2", "two")): vm.sh(f"docker create --name {n} --network {net} {'-p 127.0.0.1:8080:80' if n == 'a1' else ''} alpine {WEB}; echo {n} >name; docker cp -q name {n}:/name; docker start {n}")
    get = lambda net, host: f"docker run --rm --network {net} alpine wget -T 2 -qO- http://{host}/"
    eq(vm.sh(get("one", "a1") + ";" + get("one", "b1") + ";" + get("two", "c2")), "a1\nb1\nc2\n")
    vm.sh(get("two", "a1") + " 2>&1", 1); ip = vm.sh("docker inspect -f '{{.NetworkSettings.Networks.one.IPAddress}}' a1").strip()
    vm.sh(get("bridge", ip) + " 2>&1", 1) # networks are separate
    vm.ok("wait_port", port=8080); r = vm.ok("tcp", port=8080, stdin="GET / HTTP/1.0\r\n\r\n"); assert r["stdout"].endswith("\r\n\r\na1\n"), r
    vm.sh("docker rm -f a1 b1 c2; docker network rm one two"); eq(vm.sh("ls /sys/class/net"), "docker0\nlo\n")

@vms(READY, COLD4)
def builds(vm):
    """Real builds with BuildKit: stages, a cache mount, a secret, the layer cache, an ignored file, a failure."""
    vm.ok("write", path="app/Dockerfile", content="""FROM alpine AS build
WORKDIR /src
COPY . .
RUN --mount=type=cache,target=/cache echo $(($(cat /cache/n 2>/dev/null || echo 0) + 1)) >/cache/n && sort words >sorted && cp /cache/n n
FROM alpine
ARG WHO=nobody
COPY --from=build /src/sorted /src/n /out/
RUN --mount=type=secret,id=key sha256sum </run/secrets/key >/out/sum && ls /out && echo $WHO >/out/who
USER 1234
ENTRYPOINT ["cat", "/out/sorted", "/out/who", "/out/n"]
"""); vm.ok("write", path="app/words", content="pear\napple\nfig\n"); vm.ok("write", path="app/skip.log", content="x" * 100); vm.ok("write", path="app/.dockerignore", content="*.log\n"); vm.ok("write", path="key", content="s3cret")
    build = "docker build -q -t app --build-arg WHO=me --secret id=key,src=key app"
    vm.sh(build); one = vm.sh(LAYERS); eq(vm.sh("docker run --rm app").split(), ["apple", "fig", "pear", "me", "1"])
    eq(vm.sh(build.replace("-q", "--progress plain") + " 2>&1 | grep -c CACHED"), "5\n"); eq(vm.sh(LAYERS), one)
    vm.ok("write", path="app/words", content="b\na\n"); vm.sh(build); eq(vm.sh("docker run --rm app").split(), ["a", "b", "me", "2"])
    eq(vm.sh("docker history --no-trunc app | grep -c s3cret", 1), "0\n")
    vm.sh("docker save app | gzip -1 >app.tgz; docker rmi -f app >/dev/null; docker load -q -i app.tgz; docker run --rm app >/dev/null"); assert "exit code: 5" in vm.sh("printf 'FROM alpine\\nRUN exit 5\\n' | docker build - 2>&1", 1)
    vm.sh("docker build -q - <<E\nFROM python\nE", 1); eq(vm.sh("ls -A").split(), ["app", "app.tgz", "key"]) # no network, and no files of the client

@vms(READY, COLD4)
def compose(vm):
    vm.ok("write", path="compose.yaml", content="""services:
  db: {image: alpine, command: ["sh", "-c", "echo row >/data/t; touch /data/ready; exec sleep 1000"], volumes: ["data:/data"], healthcheck: {test: ["CMD", "test", "-f", "/data/ready"], interval: 100ms, retries: 50}}
  web: {build: web, depends_on: {db: {condition: service_healthy}}, volumes: ["data:/data:ro"], ports: ["127.0.0.1:9000:80"], deploy: {replicas: 1}}
volumes: {data: {}}
"""); vm.ok("write", path="web/Dockerfile", content="FROM alpine\nCOPY s /s\nCMD sh /s\n"); vm.ok("write", path="web/s", content=WEB.replace("/name", "/data/t"))
    vm.sh("docker compose up -d --build --quiet-build --wait 2>&1"); vm.ok("wait_port", port=9000); assert vm.ok("tcp", port=9000, stdin="GET / HTTP/1.0\r\n\r\n")["stdout"].endswith("row\n")
    eq(vm.sh("docker compose ps --services | sort"), "db\nweb\n"); vm.sh("docker compose down -v -t 1 2>&1"); eq(vm.sh("docker ps -aq; docker volume ls -q"), "")

@vms(READY, COLD4)
def many_at_once(vm):
    vm.sh("for i in $(seq 12); do docker run --rm -v /workspace:/w alpine sh -c \"seq $((i*1000)) | md5sum >/w/o$i\" & done; wait", timeout_ms=60000)
    eq(vm.sh("for i in $(seq 12); do seq $((i*1000)) | md5sum | cmp - o$i || echo bad; done; docker ps -aq"), "")
    vm.sh("for i in $(seq 6); do printf 'FROM alpine\\nRUN echo '$i' >/n; seq 20000 | sha256sum >/s\\n' | docker build -q -t t$i - & done; wait"); eq(vm.sh("for i in $(seq 6); do docker run --rm t$i cat /n; done").split(), list("123456"))

@vms(READY, COLD4)
def back_and_forth(vm):
    """Going back takes containers, images, volumes and the engine with it, all to the same instant."""
    vm.sh(TICK); vm.sh("docker volume create vol; docker run --rm -v vol:/d alpine sh -c 'echo old >/d/f'")
    state = "docker ps --format '{{.Names}}' | sort; docker images -q | sort; docker run --rm -v vol:/d alpine cat /d/f"
    before, n = vm.sh(state), int(vm.sh("docker exec tick cat /n"))
    def change(tag):
        vm.sh(f"docker run --rm -v vol:/d alpine sh -c 'echo {tag} >/d/f'; docker run -d --name x{tag} alpine sleep 1000; printf 'FROM alpine\\nRUN echo {tag} >/t\\n' | docker build -q -t i{tag} -; docker exec tick touch /{tag}")
    t1 = vm.ok("savepoint")["ticket"]; change("one"); mid = vm.sh(state); t2 = vm.ok("savepoint")["ticket"]; change("two"); vm.sh("docker rm -f tick xone; docker rmi -f ione")
    vm.ok("rollback", ticket=t2); eq(vm.sh(state), mid); vm.sh("docker exec tick test -f /one && docker exec tick test ! -f /two && docker run --rm ione cat /t"); vm.ok("rollback", ticket=t1); eq(vm.sh(state), before)
    vm.ok("mark"); change("three"); vm.ok("rewind"); eq(vm.sh(state), before); change("four"); vm.ok("rewind"); vm.ok("unmark"); eq(vm.sh(state), before)
    r = vm.ok("trial", language="exec", cmd="docker rm -f tick >/dev/null; docker volume rm -f vol; docker ps -aq | wc -l"); eq(r["stdout"], "vol\n0\n"); eq(vm.sh(state), before)
    r = vm("exec_many", commands=[{"cmd": "docker rm -f tick"}, {"cmd": "exit 4"}]); eq((r["ok"], r["code"], r["rolled_back"]), (False, 4, True)); eq(vm.sh(state), before)
    a = int(vm.sh("docker exec tick cat /n")); assert a > n; time.sleep(0.2); assert int(vm.sh("docker exec tick cat /n")) > a

@vms(READY, COLD4)
def live_branches(vm):
    """Branches of a VM with running containers go on independently, all from the same point."""
    name = f"dkb{os.getpid()}-{next(ids)}"
    vm.sh(TICK); vm.sh("docker network create one; docker run -d --name web --network one -p 127.0.0.1:8080:80 alpine " + WEB + "; docker exec web sh -c 'echo base >/name'"); vm.ok("wait_port", port=8080)
    ask = lambda b: b.ok("tcp", port=8080, stdin="GET / HTTP/1.0\r\n\r\n")["stdout"].split()[-1]
    fds = vm.template(); vm.ok("snapshot", name=name); vm.sh("docker exec web sh -c 'echo parent >/name'")
    def branch(i):
        with Box(*([] if i % 2 else ["--from", name]), fds=fds if i % 2 else ()) as kid:
            eq(ask(kid), "base"); n = int(kid.sh("docker exec tick cat /n")); kid.sh(f"docker exec web sh -c 'echo kid{i} >/name'; printf 'FROM alpine\\nRUN echo {i} >/t\\n' | docker build -q -t mine -; docker run --rm --network one alpine wget -qO- http://web/ | grep -qx kid{i}")
            eq((ask(kid), kid.sh("docker run --rm mine cat /t")), (f"kid{i}", f"{i}\n")); assert int(kid.sh("docker exec tick cat /n")) > n
            if i < 2: kid.ok("rewind"); eq(ask(kid), "base"); kid.sh("docker run --rm mine 2>/dev/null", 125)
    with cf.ThreadPoolExecutor(4) as ex: list(ex.map(branch, range(6)))
    eq(ask(vm), "parent"); vm.sh("docker run --rm mine 2>/dev/null", 125)
    vm.ok("restore", name=name); eq(ask(vm), "base"); vm.ok("delete", name=name)
    for fd in fds: os.close(fd)

@test
def disk_is_kept():
    """With --disk an orderly end stops the engine first. Images, volumes and stopped containers are there the next time, one that restarts runs again."""
    with tempfile.TemporaryDirectory(dir=HOME / "tmp") as d:
        disk = d + "/disk.img"
        with Box("--disk", disk, checkpoints=False) as vm:
            vm.sh("printf 'FROM alpine\\nRUN echo kept >/t\\n' | docker build -q -t mine -; docker volume create vol; docker run -v vol:/d --name done alpine sh -c 'echo v >/d/f; echo said'")
            vm.sh("docker run -d --name up --restart always alpine sh -c 'trap \"echo stopped >>/log; exit 0\" TERM; echo started >>/log; while :; do sleep 0.05; done'"); time.sleep(0.2)
        with Box("--disk", disk, checkpoints=False) as vm:
            eq(vm.sh("docker run --rm mine cat /t; docker run --rm -v vol:/d alpine cat /d/f; docker logs done"), "kept\nv\nsaid\n"); end = time.time() + 10
            while vm.sh("docker exec up cat /log 2>/dev/null; true") != "started\nstopped\nstarted\n": assert time.time() < end; time.sleep(0.1)
            vm.p.send_signal(signal.SIGKILL); vm.p.wait(); vm.p.stdin.close = lambda: None; vm.p.wait = lambda *_: 0
        with Box("--disk", disk, checkpoints=False) as vm: eq(vm.sh("docker run --rm mine cat /t"), "kept\n") # after a crash

@vms(READY, COLD4)
def engine_that_ends(vm):
    """Root in the guest can end the engine. The VM says so and goes on, and going back brings the engine back."""
    vm.sh(TICK); t = vm.ok("savepoint")["ticket"]; vm("exec", cmd="docker run --rm --privileged --pid host alpine pkill -9 dockerd", timeout_ms=5000)
    eq(vm.sh("echo still here"), "still here\n"); eq(vm.ok("info")["guest_docker_engine"], "ended"); vm.sh("docker ps 2>/dev/null", 1); vm.ok("rollback", ticket=t)
    eq(vm.ok("info")["guest_docker_engine"], "running"); eq(vm.sh("docker ps --format '{{.Names}}'; docker run --rm alpine echo again"), "tick\nagain\n")

@test
def engine_that_cannot_start():
    with tempfile.TemporaryDirectory(dir=HOME / "tmp") as d:
        disk = d + "/disk.img"
        with Box("--disk", disk, checkpoints=False) as vm: vm.sh("docker run --rm -v /etc/docker:/e alpine sh -c 'printf \"{\\\"no-such-\\\\u001b[31msetting\\\": 1}\" >/e/daemon.json'")
        r = bb("run", "--docker", "--disk", disk, "docker", "echo ran"); eq((r.returncode, r.stdout), (125, "")); assert "the Docker engine did not start" in r.stderr and "no-such-" in r.stderr and "\033" not in r.stderr, r.stderr


def main():
    if not (HOME / "snapshots/docker").exists(): sys.exit("run scripts/setup-docker.sh first")
    want = sys.argv[1:]; runs = [r for r in RUNS if not want or r[0] in want]; before, bad = set(os.listdir(HOME / "tmp")), 0
    def go(r):
        t = time.time()
        try: r[2](); return r, None, time.time() - t
        except Exception: return r, traceback.format_exc()[-2200:], time.time() - t
    with cf.ThreadPoolExecutor(4) as ex:
        for (name, where, _), err, dt in ex.map(go, runs):
            print(f"{'FAIL' if err else 'ok  '} {name} {where} ({dt:.2f}s)", flush=True); bad += bool(err)
            if err: print(err)
    left = set(os.listdir(HOME / "tmp")) - before
    if left: bad += 1; print("FAIL leaked", left)
    print(f"{len(runs)} runs of {len({r[0] for r in runs})} tests of the Docker profile, {bad} failed"); sys.exit(bool(bad))


main()
