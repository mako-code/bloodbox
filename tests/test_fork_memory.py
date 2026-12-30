"""Forks leave out memory that the guest has freed, and keep every byte in use."""
import os
from pathlib import Path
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


def anonymous_mib(vm):
    with open(f"/proc/{vm.process.pid}/smaps_rollup") as f:
        return next(int(line.split()[1]) for line in f if line.startswith("Anonymous:")) / 1024


class LargeFork(unittest.TestCase):
    OPTIONS = {}
    MEMORY, SIZE = 512, 90000000
    # Fragment the RAM: keep every second small file between freed ones.
    FILL = """set -e
mkdir -p /tmp/keep
head -c %d /dev/urandom >/tmp/keep/large
mkdir /tmp/drop
i=0; while [ $i -lt 5000 ]; do
  echo $i >/tmp/keep/$i; echo $i >/tmp/drop/$i; i=$((i+1))
done
rm -rf /tmp/drop
cat /tmp/keep/* | sha256sum"""
    LONG = "for i in 1 2 3 4; do %s >/dev/null; done; %s" % (DIGEST, DIGEST)
    EDIT = "head -c 9000000 /dev/urandom >/tmp/keep/%s; rm /tmp/keep/1?; " \
           "dd if=/dev/urandom of=/tmp/keep/large bs=5000 count=300 seek=%d conv=notrunc 2>/dev/null; " + DIGEST

    def parent(self, **options):
        vm = Box("alpine", memory=self.MEMORY, checkpoints=True, **self.OPTIONS, **options)
        self.addCleanup(vm.close)
        return vm, output(vm, self.FILL % self.SIZE)

    def switched(self, child):
        # The checkpoint holds more than 96 MiB. Its host may be out of huge pages.
        if anonymous_mib(child) < self.SIZE / 1e6:
            self.skipTest("the host has too few huge pages")

    def check_contents(self):
        vm, digest = self.parent()
        with vm.fork() as child:
            self.assertLess(anonymous_mib(child), 60)
            self.assertEqual(output(child, self.LONG), digest)
            self.switched(child)
            for value in range(3):  # every rewind keeps the copy
                changed = output(child, self.EDIT % (value, 100 + value))
                self.assertNotEqual(changed, digest)
                output(child, REUSE % ("a", "a"))
                self.assertEqual(output(child, DIGEST), changed)
                child.rewind()
                self.assertEqual(output(child, "ls /tmp/keep | wc -l").strip(), "5001")
                self.assertEqual(output(child, self.LONG), digest)
        self.assertEqual(output(vm, DIGEST), digest)


class ForkCopy(LargeFork):
    """A long command in a large fork moves its shared RAM to a private copy."""

    def test_contents_survive_the_switch(self):
        self.check_contents()

    def test_savepoints_forks_and_trims_after_the_switch(self):
        vm, digest = self.parent()
        with vm.fork() as child:
            output(child, self.LONG)
            self.switched(child)
            first = output(child, self.EDIT % ("a", 7))
            outer = child.create_savepoint()
            second = output(child, self.EDIT % ("b", 900))
            inner = child.create_savepoint()
            output(child, self.EDIT % ("c", 5000))
            child.rollback(inner)
            self.assertEqual(output(child, DIGEST), second)
            with child.fork() as leaf:
                self.assertEqual(output(leaf, self.LONG), second)
                output(leaf, self.EDIT % ("d", 40))
                leaf.rewind()
                self.assertEqual(output(leaf, DIGEST), second)
            child.rollback(outer)
            self.assertEqual(output(child, DIGEST), first)
            output(child, REUSE % ("b", "b"))
            child.trim()
            self.assertEqual(output(child, DIGEST), first)
            child.rewind()
            child.trim()
            self.assertEqual(output(child, self.LONG), digest)

    def test_switch_after_a_savepoint_and_a_rewind(self):
        vm, digest = self.parent()
        with vm.fork() as child:
            ticket = child.create_savepoint()
            changed = output(child, self.EDIT % ("a", 70))
            self.assertEqual(output(child, self.LONG), changed)
            child.rollback(ticket)
            self.assertEqual(output(child, self.LONG), digest)
            child.rewind()
            self.assertEqual(output(child, self.LONG), digest)

    def test_named_snapshot_after_the_switch(self):
        vm, _ = self.parent()
        name = "switch-" + uuid4().hex
        with vm.fork() as child:
            output(child, self.LONG)
            changed = output(child, self.EDIT % ("a", 70))
            child.snapshot(name)
            try:
                with Box("alpine", memory=512, snapshot=name, checkpoints=True, **self.OPTIONS) as other:
                    self.assertEqual(output(other, self.LONG), changed)
                    output(other, self.EDIT % ("b", 71))
                    other.rewind()
                    self.assertEqual(output(other, self.LONG), changed)
            finally:
                child.delete(name)

    def test_switch_under_a_background_job(self):
        vm, digest = self.parent()
        vm.start_job("i=0; while :; do i=$((i+1)); head -c 3000000 /dev/zero | tr '\\000' y | "
                     "tr -d y | wc -c | grep -qx 0 || touch /tmp/bad; echo $i >/tmp/turn; done")
        output(vm, "while ! test -s /tmp/turn; do sleep 0.02; done")
        for _ in range(3):
            with vm.fork() as child:
                self.assertEqual(output(child, self.LONG + "; ! test -e /tmp/bad"), digest)
                output(child, "a=$(cat /tmp/turn); while test \"$a\" = \"$(cat /tmp/turn)\"; do sleep 0.02; done")

    def test_switch_under_parallel_writers(self):
        # Each writer checks a counter and a block that it keeps rewriting.
        writer = """for w in 1 2 3 4 5 6; do (
          i=0; while [ $i -lt 150 ]; do
            head -c 200000 /dev/zero | tr '\\000' $w >/tmp/w$w
            test "$(tr -d $w </tmp/w$w | wc -c)$(wc -c </tmp/w$w)" = 0200000 || touch /tmp/bad
            i=$((i+1)); echo $i >/tmp/n$w
          done) & done; wait; cat /tmp/n?; test ! -e /tmp/bad"""
        vm, digest = self.parent()
        for _ in range(3):
            with vm.fork() as child:
                self.assertEqual(output(child, writer).split(), ["150"] * 6)
                self.switched(child)
                self.assertEqual(output(child, DIGEST), digest)
                child.rewind()
                self.assertEqual(output(child, writer).split(), ["150"] * 6)
                self.assertEqual(output(child, DIGEST), digest)

    def test_explicit_policies(self):
        vm, digest = self.parent(restore="copy")
        with vm.fork() as child:  # thousands of extents must not disable the copy
            self.assertGreater(anonymous_mib(child), 90)
            self.assertEqual(output(child, DIGEST), digest)
        vm, digest = self.parent(restore="shared")
        with vm.fork() as child:
            self.assertEqual(output(child, self.LONG), digest)
            self.assertLess(anonymous_mib(child), 90)


@unittest.skipUnless((ROOT/"build/vmlinux-smp").exists(), "run make smp")
class ForkCopyParallel(ForkCopy):
    """The other vCPUs have to stop in the middle of the command."""
    OPTIONS = {"cpus": 4}


@unittest.skipUnless((ROOT/"build/vmlinux-link").exists(), "run make link")
class ForkCopyNetwork(ForkCopy):
    OPTIONS = {"cpus": 2, "allow_hosts": ["example.com"]}


class ForkCopyLarge(LargeFork):
    """More than 256 MiB are copied only while the host has plenty of huge pages."""
    MEMORY, SIZE = 1024, 280000000

    def test_contents_survive_the_switch(self):
        self.check_contents()


class SmallRewind(unittest.TestCase):
    """A small fork is a copy from the start. It rewinds in place."""
    # Fill new memory with nonzero bytes, so that a leftover page would show.
    NEW = "head -c %d /dev/zero | tr '\\000' x >/tmp/new; "

    def check(self, vm, sizes):
        digest = output(vm, "mkdir /tmp/keep; seq 300000 >/tmp/keep/a; echo b >/tmp/keep/b; " + DIGEST)
        vm.shell("STATE=kept")
        with vm.fork() as child:
            for size in sizes:
                changed = output(child, self.NEW % size + "seq 9 200009 >/tmp/keep/a; rm /tmp/keep/b; " + DIGEST)
                self.assertNotEqual(changed, digest)
                child.shell("STATE=lost")
                child.rewind()
                self.assertEqual(child.shell("echo $STATE")["stdout"], "kept\n")
                self.assertEqual(output(child, DIGEST), digest)
                self.assertEqual(output(child, "test ! -e /tmp/new && head -c 20000000 /dev/zero >/tmp/z && "
                                               "tr -d '\\000' </tmp/z | wc -c").strip(), "0")
            with child.fork() as leaf:
                self.assertEqual(output(leaf, DIGEST), digest)
            ticket = child.create_savepoint()
            output(child, "rm /tmp/keep/a")
            child.rollback(ticket)
            self.assertEqual(output(child, DIGEST), digest)
        self.assertEqual(output(vm, DIGEST), digest)

    def test_repeated_rewinds(self):
        smp = (2,) if (ROOT/"build/vmlinux-smp").exists() else ()
        for policy in ("auto", "small"):
            for cpus in (1, *smp):
                with self.subTest(policy=policy, cpus=cpus), \
                        Box("alpine", memory=256, cpus=cpus, page_policy=policy, checkpoints=True) as vm:
                    self.check(vm, (1000, 20000000, 90000000, 3000000))

    @unittest.skipUnless(os.getenv("BLOODBOX_TEST_LARGE") == "1", "set BLOODBOX_TEST_LARGE=1")
    def test_large_requested_copy(self):
        # Above 1 GiB, the first rewind maps the checkpoint again.
        with Box("alpine", memory=2560, restore="copy", checkpoints=True) as vm:
            output(vm, "head -c 1100000000 /dev/urandom >/tmp/large")
            self.check(vm, (1000,))


class CopyThreads(unittest.TestCase):
    """The copies must not depend on the number of threads that share them."""

    def test_few_host_cpus(self):
        allowed = os.sched_getaffinity(0)
        self.addCleanup(os.sched_setaffinity, 0, allowed)
        for cpus in (1, 2, 3):
            if len(allowed) < cpus:
                self.skipTest("the host has too few CPUs")
            os.sched_setaffinity(0, set(sorted(allowed)[:cpus]))
            with self.subTest(cpus=cpus), Box("alpine", memory=512, checkpoints=True) as vm:
                output(vm, "mkdir /tmp/keep; seq 200000 >/tmp/keep/a")
                names = [(t/"comm").read_text().strip() for t in Path(f"/proc/{vm.process.pid}/task").iterdir()]
                self.assertEqual(names.count("bloodbox-copy"), cpus - 1)
                small = output(vm, DIGEST)
                with vm.fork() as child:
                    self.assertEqual(output(child, DIGEST), small)
                    output(child, "echo changed >/tmp/keep/a")
                    child.rewind()
                    self.assertEqual(output(child, DIGEST), small)
                output(vm, "head -c 110000000 /dev/urandom >/tmp/keep/b")
                large = output(vm, DIGEST)
                with vm.fork() as child:
                    self.assertEqual(output(child, ForkCopy.LONG), large)
                    output(child, "echo changed >/tmp/keep/b")
                    child.rewind()
                    self.assertEqual(output(child, ForkCopy.LONG), large)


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
