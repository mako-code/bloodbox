"""Check the first-loop benchmark's timing boundaries without starting a guest."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bloodbox import ROOT

with patch.object(sys, "path", [str(ROOT / "bench"), *sys.path]):
    from bench import launch


class FirstLoop(unittest.TestCase):
    def test_ready_then_two_complete_loops(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(launch, "Box") as box,
            patch.object(launch, "time") as clock,
            patch.object(launch, "pss") as pss,
            patch.object(launch, "allocator", return_value={}),
            patch.object(Path, "read_text", return_value="VmHWM: 42 kB"),
        ):
            root = Path(tmp)
            (root / "state").mkdir()
            cache = root / "state/.boot.alpine.64.1"
            cache.touch()
            vm = box.return_value.__enter__.return_value
            vm.info.return_value = dict(page_policy="small")
            vm.metrics.return_value = dict(cpu_us=0)
            commands = []
            outputs = dict(launch.STEPS + [("printf ready", "ready")])
            # Give preparation, readiness and the two loops distinct costs.
            costs = iter([100, 1] + [4] * 5 + [2] * 5)
            clock.perf_counter_ns.return_value = 0

            def execute(action, *, cmd, **kwargs):
                commands.append(cmd)
                clock.perf_counter_ns.return_value += next(costs) * 1000
                if cmd == "true":
                    self.assertFalse(cache.exists())
                    cache.touch()
                    return
                return dict(stdout=outputs[cmd], stderr="", stdout_truncated=False, stderr_truncated=False)

            vm.checked.side_effect = execute
            pss.side_effect = lambda vm: len(commands)
            row = launch.attempt(root, "alpine", "small", 0, 0, first_loop=True)
        self.assertEqual(box.call_count, 2)
        self.assertEqual(commands, ["true", "printf ready"] + [cmd for cmd, _ in launch.STEPS] * 2)
        self.assertEqual((row["first_us"], row["first_loop_us"], row["warm_us"]), (1, 20, 10))
        self.assertEqual((row["first_pss_kib"], row["first_loop_pss_kib"], row["final_pss_kib"]), (2, 7, 12))
        self.assertEqual(launch.bloodbox.ROOT, ROOT)
