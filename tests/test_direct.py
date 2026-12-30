"""Read-only EROFS images. All mappings and CoW writes run inside real guests."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import unittest
import uuid

from bloodbox import Box, ROOT, Link, Volume

BUILD = ROOT/"build"
PROBE = BUILD/"guest-image"
READY = all((BUILD/name).is_file() for name in (
    "vmlinux-direct", "vmlinux-direct-smp", "alpine-dax.erofs", "ubuntu-dax.erofs", "guest-image",
))


def tag():
    return "dax-"+uuid.uuid4().hex


def image_check(vm):
    return vm.checked("exec", cmd="""
set -eu
test "$(id -u)" = 1000
stat -c '%u:%g:%a:%s:%Y' /bin/sh /etc/os-release
sha256sum /bin/sh /etc/os-release
readlink /bin/sh
""")["stdout"]


@unittest.skipUnless(READY, "run make direct build/guest-image")
class Direct(unittest.TestCase):
    def test_artifacts_and_mapping(self):
        images = json.loads(subprocess.check_output([ROOT/"bloodbox","images"]))
        for base in ("alpine", "ubuntu"):
            name = base+"-dax"
            with self.subTest(image=base):
                entry = next(i for i in images if i["name"] == name)
                self.assertEqual(entry["format"], "erofs-dax")
                self.assertEqual(entry["bytes"] % (2 << 20), 0)
                with Box(base) as packed:
                    expected = image_check(packed)
                    packed.put("inspect", PROBE.read_bytes())
                    r = packed.checked("exec", cmd="chmod 700 inspect && echo A | ./inspect /bin/sh")
                    self.assertRegex(r["stdout"], r"^cached \d+\nreloaded 65\n$")
                with Box(name) as direct:
                    self.assertTrue(direct.info()["direct"])
                    self.assertEqual(image_check(direct), expected)
                    direct.put("inspect", PROBE.read_bytes())
                    r = direct.checked("exec", cmd="chmod 700 inspect && echo A | ./inspect /bin/sh")
                    self.assertRegex(r["stdout"], r"^direct \d+\nreloaded 65\n$")
                    direct.trim()
                    direct.stop()
                    direct.boot()
                    self.assertEqual(image_check(direct), expected)

    def test_low_memory_and_conventional_kernel_rejected(self):
        for env, msg in (({"BLOODBOX_KERNEL":"ubuntu"}, "compact agent kernel"),
                         ({"BLOODBOX_MEMORY_MIB":"32"}, "at least 64 MiB")):
            import os
            proc = subprocess.run([BUILD/"bloodbox", "doctor", "alpine-dax"], cwd=ROOT,
                                  env={**os.environ, **env}, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(msg, proc.stderr)

    def test_smp_volume_and_link(self):
        volume = Volume.create(tag(), 64)
        self.addCleanup(volume.delete)
        with Link() as pair, Box("ubuntu-dax", cpus=4, memory=192, volume=volume, link=pair.left) as vm:
            self.assertTrue(vm.info()["network"])
            vm.checked("exec", cmd="test $(nproc) = 4 && printf original >/data/x")
            vm.mark()
            vm.checked("exec", cmd="printf changed >/data/x")
            vm.rewind()
            vm.unmark()
            with vm.template() as seed, seed.branch() as branch:
                self.assertFalse(branch.info()["network"])
                self.assertEqual(branch.checked("exec", cmd="cat /data/x")["stdout"], "original")
                branch.checked("exec", cmd="rm /data/x")
            self.assertEqual(vm.checked("exec", cmd="cat /data/x")["stdout"], "original")

    def test_trained_image_hints_and_rollback(self):
        name = tag()
        with Box("ubuntu-dax") as vm:
            vm.write("log", "start")
            sample = "sha256sum /bin/sh >log"
            with vm.template() as base, base.trained(lambda b: b.exec(sample)) as ready:
                with ready.branch() as b:
                    info = b.info()
                    if info["prefetch"]:
                        self.assertEqual(info["hint_pages"], ready.trained_pages)
                        self.assertTrue(0 < info["direct_hint_kib"] <= 65536)
                    self.assertEqual(b.read("log"), "start")
                    b.checked("exec",cmd=sample)
                    b.rewind()
                    self.assertEqual(b.read("log"), "start")
            vm.snapshot(name, warmup=sample)
            try:
                for prefetch in (True, False):
                    with Box("ubuntu-dax", prefetch=prefetch, snapshot=name) as restored:
                        meta = restored.info()
                        self.assertEqual(meta["direct_hint_kib"] > 0, meta["prefetch"])
                        self.assertEqual(restored.read("log"), "start")
                        self.assertEqual(image_check(restored), image_check(vm))
            finally:
                vm.delete(name)

    @unittest.skipUnless((BUILD/"node-dax.erofs").is_file(), "build node-dax.erofs")
    def test_live_private_mappings(self):
        name = tag()
        with Box("node-dax", memory=256) as vm:
            command = "sha256sum /usr/local/bin/node"
            initial = vm.checked("exec", cmd=command, timeout_ms=60000)["stdout"]
            vm.put("inspect", PROBE.read_bytes())
            vm.checked("exec",cmd="chmod 700 inspect")
            with vm.popen(["./inspect","/usr/local/bin/node"]) as proc:
                self.assertRegex(proc.io(wait_ms=20000, readline=True).stdout, rb"^direct \d+\n$")
                def finish(b, x):
                    with b.attach_process(proc.id) as child:
                        out = child.communicate(bytes([x]), timeout_ms=20000)
                        self.assertEqual((out.code, out.stdout, out.stderr),
                                         (0, f"reloaded {x}\n".encode(), b""))
                    self.assertEqual(b.checked("exec",cmd=command)["stdout"], initial)
                vm.snapshot(name)
                try:
                    with vm.template() as seed:
                        def branch(x):
                            with seed.branch() as b:
                                finish(b, x)
                        with ThreadPoolExecutor(max_workers=2) as workers:
                            list(workers.map(branch, [65, 66]))
                    vm.mark()
                    finish(vm, 67)
                    vm.rewind()
                    vm.unmark()
                    finish(vm, 68)
                    vm.restore(name)
                    finish(vm, 69)
                finally:
                    vm.delete(name)

    def test_small_memory_workloads(self):
        for image,cmd in {
            "node": "node -e 'console.log(21*2)'",
            "python": "python -c 'print(21*2)'",
            "gcc": "echo 'int main(void){return 0;}' >t.c && gcc -O2 t.c && ./a.out && echo 42"
        }.items():
            if not (BUILD/(image+"-dax.erofs")).is_file():
                continue
            with self.subTest(image=image), Box(image+"-dax", memory=64) as vm:
                r = vm.checked("exec", cmd=cmd, timeout_ms=30000)
                self.assertEqual((r["stdout"], r["stderr"]), ("42\n", ""))
                vm.checked("exec", cmd="grep -qx 'oom_kill 0' /proc/vmstat")


if __name__ == "__main__":
    unittest.main()
