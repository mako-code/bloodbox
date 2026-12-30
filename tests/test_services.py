"""Small end-to-end pass of the live database and HTTP workload harness."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from bloodbox import ROOT


@unittest.skipUnless(all((ROOT/"build"/s).exists() for s in (
    "postgres.sqfs","nginx.sqfs","redis.sqfs","vmlinux-smp","vmlinux-storage")),
    "make service-images smp storage")
class Services(unittest.TestCase):
    def test_servers(self):
        with tempfile.TemporaryDirectory(dir=ROOT/"build") as directory:
            output = Path(directory)/"pilot.json"
            run = subprocess.run([sys.executable,"bench/services.py","--clients","4","--transactions","25",
                    "--branches","2","--keys","257","--requests","10","--output",output],
                    cwd=ROOT, timeout=300, capture_output=True,text=True)
            self.assertEqual(run.returncode,0,run.stderr[-2000:])
            results = json.loads(output.read_text())
            self.assertTrue(results["complete"])
            trials = {v["name"]:v for v in results["trials"]}
            self.assertEqual(len(trials),8)
            self.assertEqual(trials["postgres-reboot"]["options"]["history_rows"],100)
            self.assertEqual(trials["redis-reboot"]["options"]["verified"],257)
            self.assertEqual(len(trials["nginx-live-forks"]["samples"]),2)
