"""Automatic restore hints are bounded, optional and subordinate to explicit training."""
import os
import struct
import unittest
import uuid

from bloodbox import Box, Profile, ROOT

HINT_OFFSET = 262144 - 32768
OBSERVED = 1 << 31


class Observation(unittest.TestCase):
    def setUp(self):
        self.image = "observe-" + uuid.uuid4().hex
        image = ROOT / f"build/{self.image}.sqfs"
        os.link(ROOT / "build/alpine.sqfs", image)
        self.addCleanup(image.unlink, missing_ok=True)
        self.profile = Profile(self.image)
        self.addCleanup((ROOT / "state" / self.profile.filename).unlink, missing_ok=True)

    def test_budget_and_priority(self):
        # A copied restore needs no page list. Exercise the sharing path.
        with Box(self.image, restore="shared") as vm:
            vm.checked("exec", cmd="echo initial >one")
            vm.checked("exec", cmd="echo two >two; dd if=/dev/zero of=test bs=1M count=8")
            vm.snapshot("base")
            try:
                path = ROOT / "state" / vm.snapshots()[0].filename
                with path.open("rb") as f:
                    f.seek(HINT_OFFSET)
                    header, = struct.unpack("<I", f.read(4))
                    count = header & ~OBSERVED
                    self.assertLessEqual(count, 3968)
                    pages = list(struct.unpack(f"<{count}I", f.read(count * 4)))
                    self.assertLessEqual(sum(p >= OBSERVED for p in pages), 384)
                    ids = [p & ~OBSERVED for p in pages]
                    self.assertEqual(ids, sorted(set(ids)))
                    self.assertTrue(all(i < 64*256 for i in ids))
                vm.restore("base")
                info = vm.info()
                self.assertEqual(info["observed_pages"], count)
                self.assertEqual(info["hint_pages"], 0)
                self.assertEqual(vm.read("two"), "two\n")
                if info["prefetch"] and count:
                    self.assertTrue(header & OBSERVED)
                    self.profile.tune()
                    vm.restore("base")
                    info = vm.info()
                    self.assertTrue(info["tuned"])
                    self.assertGreater(info["hint_pages"], 0)
                    self.assertEqual(info["observed_pages"], 0)
                    with vm.template(warmup="echo child >one") as src, src.branch() as child:
                        info = child.info()
                        self.assertFalse(info["tuned"])
                        self.assertGreater(info["hint_pages"],0)
                        self.assertEqual(info["observed_pages"],0)
                        self.assertEqual(child.read("one"),"initial\n")
                with Box(self.image, snapshot="base", observe=False) as direct:
                    self.assertEqual(direct.info()["observed_pages"],0)
                    self.assertEqual(direct.read("one"),"initial\n")
            finally:
                vm.delete("base")

    def test_filter_inconsistent_hints(self):
        with Box(self.image) as vm:
            vm.checked("exec", cmd="echo keep >value")
            vm.snapshot("one")
            try:
                path = ROOT / "state" / vm.snapshots()[0].filename
                for header, words in [(OBSERVED | 3969, []), (OBSERVED | 2,[10,10]),
                                      (OBSERVED | 1,[2**30]), (OBSERVED | 385,
                                        [OBSERVED | i for i in range(385)])]:
                    with path.open("r+b") as f:
                        f.seek(HINT_OFFSET)
                        f.write(struct.pack(f"<{1+len(words)}I",header,*words))
                    vm.restore("one")
                    self.assertEqual(vm.info()["observed_pages"],0)
                    self.assertEqual(vm.read("value"),"keep\n")
            finally:
                vm.delete("one")

    def test_opt_out_and_non_applicable(self):
        cases = [{"observe":False},{"prefetch":False},{"memory":288}]
        if (ROOT / "build/vmlinux-smp").exists():
            cases.append({"cpus":2})
        for opt in cases:
            with self.subTest(**opt), Box(self.image,**opt) as vm:
                vm.checked("shell", source="echo keep >data")
                with vm.template() as src, src.branch() as child:
                    self.assertEqual(child.info()["observed_pages"], 0)
                    self.assertEqual(child.read("data"),"keep\n")
        with self.assertRaises(ValueError):
            Box(self.image,observe="0")
