"""Verify the rollback stack against kernel, interpreter and on-disk state."""
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import subprocess
import unittest
from uuid import uuid4

from bloodbox import Box, ROOT, System, Volume
from test_terminal import pump

LARGE = os.environ.get("BLOODBOX_TEST_LARGE") == "1"
SYSTEM = ROOT / "build/systems/alpine.ext4"


class SavepointState(unittest.TestCase):
    def usage(self, vm):
        state = vm.info()
        return tuple(state["savepoint_" + key + "_bytes"]
                     for key in ("memory", "shared", "disk", "disk_shared"))

    def volume(self, path=None):
        name = "levels-" + uuid4().hex
        disk = Volume.import_raw(name, path) if path else Volume.create(name, 32)
        self.addCleanup(disk.delete)
        return disk

    def test_controller_cannot_replace_vm_during_savepoint(self):
        with Box() as vm:
            vm.mark()
            point = vm.create_savepoint()
            vm.write("token", "protected")
            for op in ("mark", "rewind", "unmark", "pause", "resume", "stop", "boot", "park", "restore"):
                r = vm.call(op, name="unused")
                self.assertFalse(r["ok"], (op, r))
            self.assertFalse(vm.call("trial", cmd="echo BAD >token", to_mark=True)["ok"])
            self.assertFalse(vm.call("trial", language="steps", to_mark=True,
                                     steps=[{"op":"write","path":"token","data":"BAD"}])["ok"])
            self.assertEqual(vm.read("token"), "protected")
            vm.rollback(point)
            vm.unmark()
            with vm.savepoint():
                for end in (vm.release, vm.rollback):
                    with self.assertRaises(ValueError):
                        end(vm._managed_points[-1])
            self.assertEqual(vm.info()["savepoint_depth"], 0)
            self.assertEqual(self.usage(vm), (0, 0, 0, 0))

    def test_process_and_pty(self):
        with Box() as vm, vm.popen("printf before; cat") as proc:
            first = proc.io(limit=2, wait_ms=3000)
            self.assertEqual(first.stdout, b"be")
            a = vm.create_savepoint()
            self.assertEqual(proc.io(limit=3, wait_ms=3000).stdout, b"for")
            b = vm.create_savepoint()
            self.assertEqual(proc.io(limit=1, wait_ms=3000).stdout, b"e")
            vm.rollback(b)
            self.assertEqual(proc.io(limit=1, wait_ms=3000).stdout, b"e")
            vm.rollback(a)
            self.assertEqual(proc.io(limit=4, wait_ms=3000).stdout, b"fore")
            self.assertEqual(pump(vm, vm.term_open("stty -echo; printf READY; read x; printf %s \"$x\""),
                                  b"READY")[0], b"READY")
            a = vm.create_savepoint()
            self.assertEqual(vm.term_io("out", wait_ms=10)["input_bytes"], 3)
            b = vm.create_savepoint()
            self.assertEqual(pump(vm, vm.term_io("1\n"))[0], b"out1")
            vm.rollback(b)
            self.assertEqual(pump(vm, vm.term_io("2\n"))[0], b"out2")
            vm.rollback(a)
            self.assertEqual(pump(vm, vm.term_io("3\n"))[0], b"3")
            self.assertEqual(proc.communicate("alive").stdout, b"alive")

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
    def test_overlapping_ram(self):
        # Multiple disjoint regions must come back from the full-size base
        # even if a more recent level saved just a few packed extents.
        for sparse in (True, False):
            with self.subTest(sparse=sparse), Box("python", cpus=4 if LARGE else 1, memory=384,
                                                  sparse_ram=sparse) as source:
                source.checked("python", source="import hashlib; a=bytearray(16<<20)")
                with source.template() as seed, seed.branch() as vm:
                    code = "print(hashlib.sha256(a).hexdigest())"
                    shadow = bytearray(16 << 20)
                    vm.mark()
                    levels = []
                    for i in range(7):
                        levels.append((vm.create_savepoint(), sha256(shadow).hexdigest()))
                        p = i * (1<<20)
                        data = bytes([i + 1]) * (3<<20)
                        shadow[p:p+len(data)] = data
                        vm.checked("python", source=f"a[{p}:{p+len(data)}]=bytes([{i+1}])*(3<<20)")
                    trial = vm.trial("a[:] = bytes([37]) * len(a)", language="python")
                    self.assertTrue(trial["ok"], trial)
                    self.assertEqual(vm.python(code)["stdout"].strip(), sha256(shadow).hexdigest())
                    for i, (ticket, expected) in enumerate(reversed(levels)):
                        if i % 3 == 1:
                            vm.release(ticket)
                        else:
                            vm.rollback(ticket)
                            self.assertEqual(vm.python(code)["stdout"].strip(), expected)
                    vm.rewind()
                    self.assertEqual(vm.python(code)["stdout"].strip(), sha256(bytes(len(shadow))).hexdigest())
                    vm.unmark()

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
    def test_patch_reuse_across_levels(self):
        # Cover the last cache line, unchanged patches, adjacent equal
        # pages and a change on each side of the partial-page cutoff.
        with Box("python", memory=224, cpus=4 if LARGE else 1) as vm:
            vm.checked("python", source="import hashlib, random")
            vm.mark()
            n = (20 if LARGE else 4) << 20
            data = bytearray(random.Random(27).randbytes(n))
            vm.checked("python", source=f"a=bytearray(random.Random(27).randbytes({n}))")
            levels = []
            for i, count in enumerate([1, 1, 2, 0, 32, 33, 63, 64, 3, 3, 0, 2, 32, 6, 8, 1]):
                levels.append((vm.create_savepoint(), sha256(data).hexdigest()))
                source = []
                for block in range(count):
                    at = 63+64*block
                    value = 24+i
                    data[at::4096] = bytes([value])*(n//4096)
                    source.append(f"a[{at}::4096]=bytes([{value}])*(len(a)//4096)")
                if count:
                    data[32<<10:96<<10] = b"q"*(64<<10)
                    source.append("a[32<<10:96<<10]=b'q'*(64<<10)")
                vm.checked("python", source="\n".join(source) or "pass")
            self.assertGreater(self.usage(vm)[1], 3*n)
            for ticket, digest in reversed(levels):
                vm.rollback(ticket)
                self.assertEqual(vm.checked("python", source="print(hashlib.sha256(a).hexdigest())")
                                 ["stdout"].strip(), digest)
            self.assertEqual(self.usage(vm), (0, 0, 0, 0))
            vm.rewind()
            self.assertEqual(vm.checked("python", source="print('a' in globals())")["stdout"], "False\n")
            vm.unmark()

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
    def test_aligned_words_and_page_groups(self):
        # Map at a known page boundary. Keep long equal and consecutive
        # runs alongside per-page records, with a final incomplete group.
        n = 4096 * (3073 if LARGE else 1027)
        with Box("python", memory=224, cpus=4 if LARGE else 1) as vm:
            vm.checked("python", source="import hashlib, mmap, random")
            vm.mark()
            data = bytearray(random.Random(101).randbytes(n))
            data[:n//4] = b"a"*(n//4)
            vm.checked("python", source=f"""
a=mmap.mmap(-1,{n},flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
a[:]=random.Random(101).randbytes(len(a))
a[:len(a)//4]=b'a'*(len(a)//4)
""")
            levels = []
            def digest():
                return vm.checked("python",source="print(hashlib.sha256(a).hexdigest())")["stdout"].strip()
            for i, (off,width) in enumerate([(0,8),(7,2),(63,1),(64,8),(4088,8),(4095,1),
                                              (4,8),(56,8),(57,8),(55,9),(4087,9),(0,1)]):
                levels.append((vm.create_savepoint(),sha256(data).hexdigest()))
                first = (n//8192)*4096
                chunk = bytes([i+21])*width
                # Restore the previous edit before making a different
                # one so an older level can be the immutable base.
                src = [f"a[{first}:]=initial"] if i else [f"initial=a[{first}:]"]
                if i == 0:
                    initial = bytes(data[first:])
                data[first:] = initial
                for j in range(first+off,n,4096):
                    data[j:j+width] = chunk
                src.append(f"for j in range({first+off},len(a),4096): a[j:j+{width}]={chunk!r}")
                vm.checked("python",source="\n".join(src))
            self.assertEqual(digest(),sha256(data).hexdigest())
            trial = vm.trial("a[:]=b'Z'*len(a)",language="python")
            self.assertTrue(trial["ok"],trial)
            self.assertEqual(digest(),sha256(data).hexdigest())
            for ticket,expected in reversed(levels):
                vm.rollback(ticket)
                self.assertEqual(digest(),expected)
            self.assertEqual(self.usage(vm),(0,0,0,0))
            vm.rewind()
            vm.unmark()

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "make storage")
    def test_ext4_layers(self):
        for mode in ("file", "memory"):
            with self.subTest(mode=mode), Box("ubuntu", volume=self.volume(), cpus=4, memory=192,
                                               disk_mode=mode) as vm:
                def put(value):
                    vm.checked("exec", cmd=f"echo {value} >/data/x; sync")
                def get():
                    return vm.checked("exec", cmd="cat /data/x")["stdout"].strip()
                put("original")
                before = len(list(Path(f"/proc/{vm.process.pid}/fd").iterdir()))
                for unused in range(3):
                    a = vm.create_savepoint()
                    self.assertGreater(self.usage(vm)[2], 0)
                    put("first")
                    b = vm.create_savepoint()
                    put("second")
                    with vm.savepoint() as keep:
                        put("third")
                        keep.commit()
                    self.assertEqual(get(), "third")
                    failed = vm.exec_many(["echo bad >/data/x; sync", "false"])
                    self.assertTrue(failed["rolled_back"], failed)
                    self.assertEqual([r["code"] for r in failed["results"]], [0, 1])
                    self.assertEqual(get(), "third")
                    vm.rollback(b)
                    self.assertEqual(get(), "first")
                    vm.rollback(a)
                    self.assertEqual(get(), "original")
                    self.assertEqual(self.usage(vm), (0, 0, 0, 0))
                self.assertEqual(len(list(Path(f"/proc/{vm.process.pid}/fd").iterdir())), before)

    @unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "make storage")
    def test_memory_disk_shares_unchanged_extents(self):
        # Bypass the guest page cache. Reading back only the cached bytes
        # might miss a regression in the private block-device mapping.
        with Box(volume=self.volume(), memory=128, disk_mode="memory") as vm:
            def direct():
                return vm.checked("exec", cmd="set -o pipefail; dd if=/data/x iflag=direct bs=64k "
                                  "2>/dev/null | sha256sum")["stdout"].split()[0]
            size = 4 << 20
            expected = bytearray(b"Q")*size
            vm.checked("exec", cmd=r"head -c 4194304 /dev/zero | tr '\000' Q >/data/x; sync")
            a = vm.create_savepoint()
            first = self.usage(vm)[2]
            self.assertGreaterEqual(first, size)
            b = vm.create_savepoint()
            self.assertGreaterEqual(self.usage(vm)[3], size)
            self.assertLess(self.usage(vm)[2], first+size//2)
            vm.release(b)
            for j in (0, 1, 127, 512, 1023):
                vm.checked("exec", cmd=f"printf Z | dd of=/data/x bs=1 seek={j*4096} conv=notrunc")
                expected[j*4096] = ord("Z")
            vm.checked("exec", cmd="sync")
            b = vm.create_savepoint()
            with vm.savepoint() as kept:
                vm.checked("exec", cmd="dd if=/dev/zero of=/data/x bs=1M count=4; "
                           "dd if=/dev/zero of=/data/new bs=1M count=2; sync")
                kept.commit()
            self.assertEqual(direct(), sha256(bytes(size)).hexdigest())
            vm.rollback(b)
            self.assertEqual(direct(), sha256(expected).hexdigest())
            vm.checked("exec", cmd="test ! -e /data/new && sync")
            vm.rollback(a)
            self.assertEqual(direct(), sha256(b"Q"*size).hexdigest())
            self.assertEqual(self.usage(vm), (0, 0, 0, 0))

    @unittest.skipUnless(LARGE and SYSTEM.exists(), "make verify")
    def test_whole_system_four_disks(self):
        for kernel in (None, "ubuntu"):
            with self.subTest(kernel=kernel), System(self.volume(SYSTEM), kernel=kernel, cpus=4,
                    drives=[self.volume() for _ in range(3)], port="agent") as vm:
                vm.wait_agent()
                self.assertTrue(vm.shell("set -e; for i in b c d; do mkdir /$i; mount /dev/vd$i /$i; done")["ok"])
                def stamp(n):
                    cmd = f"for p in /root /b /c /d; do echo {n} >$p/file; done; sync"
                    self.assertTrue(vm.shell(cmd)["ok"])
                    vm.write("label", str(n))
                stamp(0)
                vm.mark()
                levels = []
                for i in range(1, 4):
                    levels.append(vm.create_savepoint())
                    self.assertGreater(self.usage(vm)[2], 0)
                    stamp(i)
                for i, ticket in reversed(list(enumerate(levels))):
                    vm.rollback(ticket)
                    self.assertEqual(vm.shell("cat /root/file /b/file /c/file /d/file")["stdout"], f"{i}\n"*4)
                    self.assertEqual(vm.read("label"), str(i))
                vm.unmark()

    def test_mcp_scope(self):
        calls = [{"method":"initialize", "id":0, "jsonrpc":"2.0"}]
        for op, args in [("write", {"path":"x","data":"before"}), ("savepoint", {}),
                         ("write", {"path":"x","data":"after"}), ("savepoint", {}),
                         ("rollback", {"ticket":1}), ("release", {"ticket":2}),
                         ("rollback", {"ticket":1}), ("read", {"path":"x"}),
                         ("release", {}), ("savepoint", {"ticket":0})]:
            calls.append(dict(id=len(calls), jsonrpc="2.0", method="tools/call",
                              params={"name":op, "arguments":args}))
        data = subprocess.run([ROOT/"bloodbox","mcp","alpine"], cwd=ROOT, timeout=30, text=True,
                              input="".join(json.dumps(s)+"\n" for s in calls),
                              capture_output=True, check=True)
        replies = [json.loads(line) for line in data.stdout.splitlines()]
        def tool(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])
        self.assertEqual((tool(2)["ticket"], tool(4)["ticket"]), (1, 2))
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual([tool(i)["savepoint_depth"] for i in (4, 6, 7)], [2, 1, 0])
        self.assertEqual(tool(8)["stdout"], "before")
        for i in (9,10):
            self.assertEqual(replies[i]["error"]["code"], -32602)
