"""Forks leave out memory that the guest has freed, and keep every byte in use."""
import os
import unittest
from uuid import uuid4

from bloodbox import Box, ROOT, Volume

# Fill and free most of the RAM, so that the per-CPU caches and the free
# lists hold stale pages next to live ones. The digest covers live data.
CHURN = """set -e
mkdir -p /tmp/keep
for i in $(seq 1 %d); do
  head -c 300000 /dev/urandom >/tmp/keep/$i
  head -c 700000 /dev/urandom >/tmp/drop.$i
done
rm -f /tmp/drop.*
cat /tmp/keep/* | sha256sum"""
DIGEST = "cat /tmp/keep/* | sha256sum"
# Reuse free memory and verify it. Runs long enough for the bulk mapping.
REUSE = """set -e
head -c 40000000 /dev/zero | tr '\\000' %s >/tmp/new
test "$(tr -d %s </tmp/new | wc -c)" = 0
rm /tmp/new"""


def output(vm, command):
    result = vm.checked("exec", cmd=command, timeout_ms=60000)
    return result["stdout"]


class ForkMemory(unittest.TestCase):
    def saved_mib(self, seed):
        return os.fstat(seed._file.fileno()).st_blocks / 2048

    def test_freed_pages_are_left_out(self):
        with Box("alpine", memory=256) as vm:
            output(vm, "true")
            with vm.template() as seed:
                empty = self.saved_mib(seed)
            output(vm, "head -c 100000000 /dev/zero | tr '\\000' x >/tmp/x; rm /tmp/x")
            for _ in range(2):  # the second template reuses the same report
                with vm.template() as seed:
                    self.assertLess(self.saved_mib(seed), empty + 24)

    def test_contents_survive_nested_forks_and_rewinds(self):
        for memory, cpus in ((256, 1), (512, 4)):
            with self.subTest(memory=memory, cpus=cpus), Box("alpine", memory=memory, cpus=cpus) as vm:
                digest = output(vm, CHURN % 60)
                with vm.fork() as child:
                    for value in "ab":
                        output(child, REUSE % (value, value))
                        self.assertEqual(output(child, DIGEST), digest)
                    child.rewind()
                    self.assertEqual(output(child, DIGEST), digest)
                    output(child, REUSE % ("c", "c"))
                    changed = output(child, "head -c 5000000 /dev/urandom >/tmp/keep/0; " + DIGEST)
                    with child.fork() as leaf:
                        self.assertEqual(output(leaf, DIGEST), changed)
                        ticket = leaf.create_savepoint()
                        output(leaf, "rm /tmp/keep/1*; " + REUSE % ("d", "d"))
                        leaf.rollback(ticket)
                        self.assertEqual(output(leaf, DIGEST), changed)
                    self.assertEqual(output(child, DIGEST), changed)
                output(vm, REUSE % ("e", "e"))
                self.assertEqual(output(vm, DIGEST), digest)

    def test_fork_during_a_background_job(self):
        job = "i=0; while :; do i=$((i+1)); head -c 3000000 /dev/zero | tr '\\000' y | " \
              "tr -d y | wc -c | grep -qx 0 || touch /tmp/bad; echo $i >/tmp/turn; done"
        for cpus in (1, 4):
            with self.subTest(cpus=cpus), Box("alpine", memory=256, cpus=cpus) as vm:
                digest = output(vm, CHURN % 30)
                vm.start_job(job)
                output(vm, "while ! test -s /tmp/turn; do sleep 0.02; done")
                for _ in range(4):
                    with vm.fork() as child:
                        output(child, REUSE % ("z", "z"))
                        output(child, "a=$(cat /tmp/turn); while test \"$a\" = \"$(cat /tmp/turn)\"; do sleep 0.02; done")
                        self.assertEqual(output(child, DIGEST + "; ! test -e /tmp/bad"), digest)
                self.assertEqual(output(vm, DIGEST + "; ! test -e /tmp/bad"), digest)


@unittest.skipUnless((ROOT/"build/vmlinux-storage").exists(), "run make storage")
class ForkDisk(unittest.TestCase):
    WRITE = "head -c 12000000 /dev/zero | tr '\\000' %s | dd of=/data/f bs=256k iflag=fullblock conv=fsync 2>/dev/null"
    READ = "dd if=/data/f bs=256k iflag=direct 2>/dev/null | sha256sum"
    # Touch single blocks too. They must not get lost next to bulk requests.
    SPARSE = "for i in 3 700 701 2500; do printf %s | dd of=/data/f bs=1 seek=$((i*4096+5)) conv=notrunc,fsync 2>/dev/null; done"

    def test_rewrites_after_the_disk_was_replaced(self):
        for mode in ("file", "memory"):
            disk = Volume.create("forkdisk-" + uuid4().hex, 64)
            try:
                with self.subTest(mode=mode), Box("alpine", volume=disk, memory=128, cpus=2, disk_mode=mode) as vm:
                    output(vm, self.WRITE % "a")
                    states = []
                    for value in "bcd":
                        states.append((output(vm, self.READ), vm.create_savepoint()))
                        output(vm, self.SPARSE % value)
                        output(vm, self.READ)
                        output(vm, self.WRITE % value)
                        output(vm, self.SPARSE % "z")
                    last = output(vm, self.READ)
                    with vm.fork() as child:
                        self.assertEqual(output(child, self.READ), last)
                        output(child, self.WRITE % "e")
                        self.assertNotEqual(output(child, self.READ), last)
                    self.assertEqual(output(vm, self.READ), last)
                    for digest, ticket in reversed(states):
                        vm.rollback(ticket)
                        self.assertEqual(output(vm, self.READ), digest)
                        output(vm, self.WRITE % "f")
            finally:
                disk.delete()


if __name__ == "__main__":
    unittest.main()
