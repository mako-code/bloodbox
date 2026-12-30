#!/usr/bin/env python3
"""Snapshots, templates and branches of VMs with much changed disk: python3 -I bench/exports.py OLD_BINARY NEW_BINARY [OUT.json]   (each binary next to its own images)
Both builds take turns. The discarded versions are held by savepoints. Every branch is checked. "Drive" is what the block files of a snapshot claim there, shared or not."""
import array, json, os, pathlib, random, socket, subprocess, sys, time
now = time.perf_counter


class VM:
    def __init__(self, bb, image, *o, fds=()):
        self.bb, self.image = bb, image; self.sock, end = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM); o += ("--from-template", ",".join(map(str, fds))) if fds else ()
        self.p = subprocess.Popen([bb, "serve", "--checkpoints", *o, image], stdin=-1, stdout=-1, env={**os.environ, "BLOODBOX_TEMPLATE_CHAN_FD": str(end.fileno())}, pass_fds=[*fds, end.fileno()]); end.close()
    def __call__(self, op, **kw): self.p.stdin.write(json.dumps({"op": op, **kw}).encode() + b"\n"); self.p.stdin.flush(); r = json.loads(self.p.stdout.readline()); assert r["ok"] and not r.get("code"), (op, str(kw)[:200], r); return r
    def template(self): self("template"); _, ctl, _, _ = self.sock.recvmsg(16, socket.CMSG_SPACE(64)); return list(array.array("i", b"".join(c[2] for c in ctl)))
    def close(self): self.sock.close(); self.p.stdin.close(); self.p.wait()


def fill(k, mib): return f"n={k}; dd if=/dev/urandom of=v bs=1M count={mib} conv=notrunc 2>/dev/null; echo {k} > k; sync"
SCATTER = "open(F, '+<', 'v'); open(R, '<', '/dev/urandom'); for ($i = 0; $i < %d; $i++) { read(R, $b, 4096); seek(F, $i * 8192, 0); print F $b } close F; system 'echo 1 > k; sync'"
CASES = {"256 MiB, nothing discarded": (256, 0, False), "256 MiB, and one version of it discarded": (256, 1, False), "256 MiB, and three versions discarded": (256, 3, False),
         "256 MiB, every other block replaced once": (256, 1, True), "24 MiB, and three versions discarded": (24, 3, False)}


def main():
    B = {"old": sys.argv[1], "new": sys.argv[2]}; random.seed(1); R = {}; drive = {}
    for case, (mib, gone, scatter) in CASES.items():
        for round_ in range(4):
            for k in random.sample(sorted(B), 2):
                vm = VM(B[k], "ubuntu", "--mem", "512"); vm("exec", cmd=fill(0, mib)); name = f"exb-{os.getpid()}"
                def t(what, f): a = now(); r = f(); R.setdefault(case, {}).setdefault(what, {}).setdefault(k, []).append((now() - a) * 1e3); return r
                for i in range(gone): vm("savepoint"); vm("exec", argv=["perl", "-e", SCATTER % (mib << 7)]) if scatter else vm("exec", cmd=fill(i + 1, mib))
                want, sum_ = f"{gone}\n", vm("exec", cmd="md5sum < v")["stdout"]
                try:
                    fds = t("template", vm.template); vm("exec", cmd="echo x > other; sync"); t("snapshot", lambda: vm("snapshot", name=name)); d = pathlib.Path(B[k]).parent / "checkpoints/ubuntu" / name
                    drive.setdefault(case, {})[k] = round(sum(f.stat().st_blocks for f in d.iterdir() if f.name.startswith("blocks")) / 2048)
                    def branch(**kw): b = VM(B[k], "ubuntu", *kw.pop("o", ()), **kw); assert b("exec", cmd="cat k")["stdout"] == want; return b
                    b = t("new branch from the template, first result", lambda: branch(fds=fds)); [os.close(f) for f in fds]; assert t("reading all 256 MiB there" if mib == 256 else "reading all there", lambda: b("exec", cmd="md5sum < v"))["stdout"] == sum_
                    t("restore of the snapshot there", lambda: b("restore", name=name)); assert b("exec", cmd="md5sum < v")["stdout"] == sum_; b.close()
                finally: vm("delete", name=name); vm.close()
    med = lambda v: round(sorted(v)[len(v) // 2], 1)
    out = {"date": time.strftime("%Y-%m-%d"), **{k: subprocess.run([b, "--version"], capture_output=True, text=True).stdout.strip() for k, b in B.items()}, "unit": "ms, median of 4", "load_average": round(os.getloadavg()[0], 1),
           "cases": {c: {**{w: {k: med(v[k]) for k in B} for w, v in x.items()}, "MiB of the drive": drive[c]} for c, x in R.items()}}
    text = json.dumps(out, indent=1); len(sys.argv) > 3 and pathlib.Path(sys.argv[3]).write_text(text + "\n")
    for c, x in out["cases"].items(): print(c); [print(f"   {w:46s} {v['old']:8} {v['new']:8}") for w, v in x.items()]


main()
