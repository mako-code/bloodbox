#!/usr/bin/env python3
"""TCP in the guest against the other ways to talk to a program there: python3 -I bench/loopback.py [OUT.json]
Every output is checked. Methods take turns in random order in one VM, except where a VM has to start. Times are those seen by the client; CPU time is that of the whole VMM process, guest included."""
import base64, json, os, pathlib, random, re, statistics, subprocess, sys, time

TOP = pathlib.Path(__file__).resolve().parent.parent; BB = str(TOP / "build/bloodbox"); now = time.perf_counter
MIB = 16
PY = """import socket, threading
def serve(port, f):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('127.0.0.1', port)); s.listen(64)
    while True:
        c, _ = s.accept(); threading.Thread(target=f, args=(c,), daemon=True).start()
def echo(c):
    with c:
        while b := c.recv(262144): c.sendall(b)
def give(c):
    with c: c.recv(1); c.sendall(bytes(%d << 20)); c.shutdown(1); c.recv(1)
def take(c):
    n = 0
    with c:
        while b := c.recv(262144): n += len(b)
        c.sendall(b'%%d' %% n)
def twice(c):
    with c:
        while c.recv(100): c.send(b'a'); c.send(b'b')
for port, f in ((7001, echo), (7002, give), (7003, take), (7004, twice)): threading.Thread(target=serve, args=(port, f)).start()
""" % MIB


class VM:
    def __init__(self, image, *o): self.p = subprocess.Popen([BB, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1)
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:300], r); return r
    def get(self, id, n, r=None, **kw):
        got = r["stdout_bytes"] if r else 0; k = 0
        while got < n: got += self("stream", connection=id, wait_ms=5000, **kw)["stdout_bytes"]; k += 1
        assert got == n; return k
    def cpu(self): t = subprocess.run(["ps", "-o", "cputime=", "-p", str(self.p.pid)], capture_output=True, text=True).stdout.strip(); m, s = t.rsplit(":", 1); return int(m.split(":")[-1]) * 60 + float(s)
    def mem(self): return float(re.search(r"Footprint: ([\d.]+) (KB|MB)", o := subprocess.run(["footprint", "-p", str(self.p.pid)], capture_output=True, text=True).stdout)[1]) / (1024 if " KB" in o.split("Footprint:")[1][:20] else 1)
    def close(self): self.p.stdin.close(); self.p.wait()


def dist(v): s = sorted(v); return {**{f"p{q}": round(s[int((len(s) - 1) * q / 100)], 3) for q in (50, 95)}, "n": len(v)}


def measure(image, cpus):
    R, out = {}, {}; vm = VM(image, "--cpus", str(cpus), "--mem", "512")
    def turns(rounds, ways):
        for i in range(rounds + 3):
            for k in random.sample(list(ways), len(ways)): t = now(); ways[k](); t = now() - t; i > 2 and R.setdefault(k, []).append(t * 1e3)
    vm("write", path="s.py", content=PY); t = now(); vm("process_start", process=1, argv=["python3", "s.py"])
    for port in (7001, 7002, 7003, 7004): assert not vm("wait_port", port=port, timeout_ms=20000)["timed_out"]
    vm("process_start", process=2, cmd="exec cat"); vm("connect", connection=1, port=7001); vm("connect", connection=2, port=7004)
    def tcp(port, data, want, **kw): r = vm("tcp", port=port, stdin=data, **kw); assert r["stdout"] == want, (r, want)
    def key(): r = vm("stream", connection=1, stdin="k", wait_ms=5000); assert r["stdout"] == "k"
    def pipe():
        o = vm("process_io", process=2, stdin="k", wait_ms=5000)["stdout"]
        while not o: o = vm("process_io", process=2, wait_ms=5000)["stdout"]
    def conn(): vm("connect", connection=9, port=7001); vm("disconnect", connection=9)
    turns(400, {"wait_port, somebody listens": lambda: vm("wait_port", port=7001), "connect and disconnect": conn, "tcp: one byte to an echo server and back": lambda: tcp(7001, "k", "k"),
                "stream: one byte to the same and back": key, "live process: one byte to cat and back": pipe})
    turns(150, {"stream: a byte to a server that answers with two small writes": lambda: vm.get(2, 2, vm("stream", connection=2, stdin="k", wait_ms=5000))})
    client = "import socket; s = socket.create_connection(('127.0.0.1', 7001)); s.sendall(b'k'); s.shutdown(1); print(s.recv(9).decode(), end='')"
    def fresh(): assert vm("exec", argv=["python3", "-c", client])["stdout"] == "k"
    turns(12, {"exec: a new python3 in the guest does one exchange": fresh})
    # Large transfers. No byte may be missing.
    def give(): vm("connect", connection=9, port=7002); assert vm.get(9, MIB << 20, vm("stream", connection=9, stdin="x", wait_ms=0, limit=262144, base64=True), limit=262144, base64=True); vm("disconnect", connection=9)
    def take():
        vm("connect", connection=9, port=7003); left = MIB << 20
        while left: left -= vm("stream", connection=9, stdin="x" * min(left, 262144), receive=False, wait_ms=5000)["input_bytes"]
        r = vm("stream", connection=9, shutdown=True, wait_ms=5000); assert r["stdout"] == str(MIB << 20), r; vm("disconnect", connection=9)
    turns(4, {f"bulk: {MIB} MiB out of a server": give, f"bulk: {MIB} MiB into a server": take})
    # CPU of 5000 small requests, of ten quiet seconds with 16 connections and of a request that waits; memory of the connections.
    for k, f in (("stream, one byte and back", key), ("tcp, one byte and back", lambda: tcp(7001, "k", "k"))):
        c = vm.cpu()
        for _ in range(5000): f()
        out[f"CPU, us per request: {k}"] = round((vm.cpu() - c) / 5000 * 1e6, 1)
    time.sleep(5); a = vm.mem()
    for i in range(20, 34): vm("connect", connection=i, port=7001)
    for i in range(20, 34): vm("stream", connection=i, stdin="k", wait_ms=5000)
    time.sleep(5); out["memory of the VMM, MiB: before and after 14 more connections with a thread each"] = [round(a, 1), round(vm.mem(), 1)]; c = vm.cpu(); time.sleep(8); out["CPU, ms per second: idle with 16 connections"] = round((vm.cpu() - c) / 8 * 1e3, 2)
    c = vm.cpu(); vm("stream", connection=1, wait_ms=5000); out["CPU, ms per second: stream that waits"] = round((vm.cpu() - c) / 5 * 1e3, 2); c = vm.cpu(); vm.p.stdin.write(b'{"op":"wait_port","port":7999,"timeout_ms":5000}\n'); vm.p.stdin.flush(); vm.p.stdout.readline(); out["CPU, ms per second: wait_port, nobody listens"] = round((vm.cpu() - c) / 5 * 1e3, 2)
    for i in range(20, 34): vm("disconnect", connection=i)
    # Connections in checkpoints: the first byte that comes back through the old connection.
    name = f"bench-{os.getpid()}"; vm("mark"); vm("snapshot", name=name)
    turns(25, {"rewind with open connections, first byte back": lambda: (vm("rewind"), key())})
    try:
        for i in range(12): t = now(); b = VM(image, "--from", name); assert b("stream", connection=1, stdin="k", wait_ms=5000)["stdout"] == "k"; t = now() - t; b.close(); i > 1 and R.setdefault("new branch with open connections, first byte back", []).append(t * 1e3)
    finally: vm("delete", name=name); vm.close()
    out = {**{k: dist(v) for k, v in R.items()}, **out}
    for k in out:
        if k.startswith("bulk"): out[k]["MiB_per_s"] = round(MIB * 1e3 / out[k]["p50"])
    return out


def main():
    random.seed(9); R = {"date": time.strftime("%Y-%m-%d"), "version": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "load_average": round(os.getloadavg()[0], 1), "unit": "ms, seen by the client"}
    for cpus in (1, 4): R[f"python, {cpus} vCPU"] = measure("python", cpus)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text("{\n" + ",\n".join(f" {json.dumps(k)}: " + ("{\n" + ",\n".join(f"  {json.dumps(a)}: {json.dumps(b)}" for a, b in v.items()) + "\n }" if isinstance(v, dict) else json.dumps(v)) for k, v in R.items()) + "\n}\n")
    for k, v in R.items(): print(k, v if not isinstance(v, dict) else "\n" + "\n".join(f"  {a:66s} " + (f"{b['p50']:9.3f} / {b['p95']:9.3f}" + (f"  {b['MiB_per_s']} MiB/s" if "MiB_per_s" in b else "") if isinstance(b, dict) else str(b)) for a, b in v.items()))


main()
