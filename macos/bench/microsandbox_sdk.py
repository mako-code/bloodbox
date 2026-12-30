#!/usr/bin/env python3
"""Comparison with the microsandbox Python SDK, commands in one running sandbox included. Every output is checked and the
order is random in each round. Run it with a Python that has `microsandbox` installed and with isolated homes:
  env -i PATH=/usr/bin:/bin HOME=/short/dir/home MSB_HOME=/short/dir/h PYTHON -I macos/bench/microsandbox_sdk.py [OUT.json]

Both: Alpine, 1 vCPU, 256 MiB, commands as uid 1000 by /bin/sh -c, image cached, host file cache warm, one client process that
keeps its connection: microsandbox through its own SDK, bloodbox through JSON lines on a pipe. File commands use /tmp on both.
microsandbox has a virtual network device with Network.none(); its fork refuses that setting, so the fork row alone uses its
default network. Its new sandboxes are created with their record in a database, and more features are set up than here."""
import asyncio, json, os, pathlib, random, re, subprocess, sys, time
import microsandbox
from microsandbox import Network, Sandbox
BB = str(pathlib.Path(__file__).resolve().parent.parent / "build/bloodbox"); now = time.perf_counter; R = {}; serial = 0
assert os.environ.get("MSB_HOME"), "set an isolated MSB_HOME"
class Msb:
    @classmethod
    async def new(cls, net=True):
        global serial; serial += 1; v = cls(); v.s = await Sandbox.create(f"b{os.getpid()}x{serial}", image="alpine", memory=256, cpus=1, user="1000", ephemeral=True, **({"network": Network.none()} if net else {})); return v
    async def sh(self, cmd, stdin=None): r = await self.s.shell(cmd, **({"stdin": stdin.encode()} if stdin else {})); assert r.exit_code == 0, r.stderr_text; return r.stdout_text
    async def fork(self): global serial; serial += 1; v = Msb(); v.s = await self.s.fork(f"b{os.getpid()}x{serial}"); return v
    async def close(self): await self.s.kill()
class Blood:
    n = 0
    @classmethod
    async def new(cls, *o): v = cls(); v.p = subprocess.Popen([BB, "serve", *o, "alpine"], stdin=-1, stdout=-1, env={}); return v
    def call(self, **k): self.p.stdin.write(json.dumps(k).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"], r; return r
    async def sh(self, cmd, stdin=None): r = self.call(op="exec", cmd=cmd, **({"stdin": stdin} if stdin else {})); assert r["code"] == 0, r; return r["stdout"]
    async def fork(self): Blood.n += 1; name = f"cmp{os.getpid()}-{Blood.n}"; self.call(op="snapshot", name=name); v = await Blood.new("--checkpoints", "--from", name); v.call(op="ping"); self.call(op="delete", name=name); return v
    async def close(self): self.p.stdin.close(); self.p.wait()
NEW = {"microsandbox": Msb.new, "bloodbox cold": Blood.new, "bloodbox snapshot": lambda: Blood.new("--snapshot")}
def add(row, k, v): R.setdefault(row, {}).setdefault(k, []).append(v)
async def timed(row, k, f): t = now(); x = await f(); add(row, k, (now() - t) * 1e3); return x
def sysmem():
    o = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout; ps = int(re.search(r"page size of (\d+)", o)[1])
    return ps / 2**20 * sum(int(re.search(k + r":\s+(\d+)", o)[1]) for k in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"))
async def main():
    random.seed(2); v = await Msb.new(); await v.sh("true"); await v.close(); forkable = True
    for i in range(22):
        for k in random.sample(list(NEW), 3):
            t = now(); v = await NEW[k](); assert await v.sh("printf ready") == "ready"; dt = (now() - t) * 1e3; await v.close()
            if i >= 2: add("new sandbox to first result", k, dt)
    for _ in range(3):
        S = {k: await NEW[k]() for k in NEW if k != "bloodbox cold"}
        for v in S.values(): [await v.sh("true") for _ in range(30)]
        for i in range(300):
            for k in random.sample(list(S), 2):
                v = S[k]; assert await timed("one command: printf", k, lambda: v.sh(f"printf {i}")) == str(i)
                assert await timed("one command: cat with stdin", k, lambda: v.sh("cat", f"in {i}")) == f"in {i}"
                async def loop():
                    await v.sh("printf 'x=%s\\n' 1 > /tmp/s"); assert await v.sh("cat /tmp/s") == "x=1\n"; await v.sh(". /tmp/s; test $x = 1"); await v.sh("sed -i s/1/2/ /tmp/s"); assert await v.sh(". /tmp/s; echo $x") == "2\n"
                await timed("five commands: write, read, test, patch, retest", k, loop)
        for i in range(40):
            for k in random.sample(list(S), 2):
                async def twenty(): assert [await S[k].sh(f"printf {j}") for j in range(20)] == [str(j) for j in range(20)]
                await timed("20 commands, one by one", k, twenty)
            for name, atomic in (("bloodbox exec_many", False), ("bloodbox exec_many, atomic", True)):
                async def group(): assert [x["stdout"] for x in S["bloodbox snapshot"].call(op="exec_many", commands=[{"cmd": f"printf {j}"} for j in range(20)], atomic=atomic)["results"]] == [str(j) for j in range(20)]
                await timed("20 commands, one by one", name, group)
        for v in S.values(): await v.close()
    A, B = await Msb.new(False), await Blood.new("--checkpoints", "--snapshot")
    for v in (A, B): await v.sh("echo parent > /tmp/f")
    for i in range(22):
        for k, v in random.sample([("microsandbox", A), ("bloodbox snapshot", B)], 2):
            t = now(); c = await v.fork(); assert await c.sh("cat /tmp/f") == "parent\n"; dt = (now() - t) * 1e3; await c.sh("echo child > /tmp/f"); assert await v.sh("cat /tmp/f") == "parent\n"; await c.close()
            if i >= 2: add("fork to first result of the child", k, dt)
    await A.close(); await B.close(); mem = {}
    for _ in range(4):
        for k in random.sample(list(NEW), 3):
            await asyncio.sleep(1); m0 = sysmem(); vs = [await NEW[k]() for _ in range(12)]
            for v in vs: assert await v.sh("printf ready") == "ready"
            await asyncio.sleep(1); m1 = sysmem(); mem.setdefault(k, []).append(round((m1 - m0) / 12, 1))
            for v in vs: await v.close()
    q = lambda x, p: round(sorted(x)[min(len(x) - 1, int(p * len(x)))], 2)
    r = {"microsandbox": microsandbox.version() if hasattr(microsandbox, "version") else __import__("importlib.metadata").metadata.version("microsandbox"), "bloodbox": subprocess.run([BB, "--version"], capture_output=True, text=True).stdout.strip(), "date": time.strftime("%Y-%m-%d"), "load_average": round(os.getloadavg()[0], 1), "unit": "ms",
         **{n: {k: {"n": len(x), "p50": q(x, .5), "p95": q(x, .95), "p99": q(x, .99)} for k, x in d.items()} for n, d in R.items()}, "system MiB per idle sandbox, 4 trials of 12": mem}
    s = "{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v)}" for k, v in r.items()) + "\n}\n"; print(s)
    if len(sys.argv) > 1: pathlib.Path(sys.argv[1]).write_text(s)
asyncio.run(main())
