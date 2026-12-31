"""The published tables must be derived from complete, consistent observations."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from bench import developer_report, dev_tasks, matrix, report


def save(path, data):
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def schedule(tools, images, count=2):
    return [dict(block=n+1, tool=t, image=i) for n,t,i in matrix.block_order(tools,images,count)]


def matrix_fixture(folder):
    run = dict(complete=True, started_utc="2026-01-01", tools=["bloodbox","qemu","crun"], images=["alpine"],
               blocks=2, boots=4, calls=4, samples_sha256={},host="Linux",cpu="Example",cpus_allowed=4)
    run["order"] = schedule(run["tools"],run["images"])
    for name in run["tools"]:
        cold = [500,600,700,800] if name == "bloodbox" else [1500,1250,250,250]
        row = dict(tool=name, image="alpine", version="1", cold_us=cold, edit_us=[3]*4,
                   agent_us=[4]*4,exec_us=[1]*4)
        if name != "crun":
            row.update(memory_mib=64,read_us=[2]*4,idle_pss_kib=[2048]*4,snapshot_us=[20]*4,
                       restore_us=[30]*4,checkpoint_kib=[512]*4,synced_us=[25]*4)
        filename = name + "-alpine.json"
        run["samples_sha256"][filename] = save(folder/filename, row)
    save(folder/"matrix.json",run)
    return run


def task_fixture():
    tools = ["bloodbox","bloodbox-dax","qemu","crun"]
    run = dict(complete=True, started_utc="2026-01-01", tools=tools, images=["python"], blocks=2,
               boots=2, calls_per_boot=2, observations=[], host="Linux", cpus_allowed=4, memory_mib=256)
    for n,t,i in matrix.block_order(tools,run["images"],2):
        sample = dict(first_task_us=3500, warm_task_us=[150,200], warm_loop_us=[800,850], teardown_us=500)
        if t != "crun":
            sample.update(after_loop_pss_kib=8192,processes=1)
        prep = dict(first_task_us=17000,warm_loop_us=[],warm_task_us=[],teardown_us=400)
        run["observations"].append(dict(tool=t,image=i,version="1",kernel="6",guest_uid=1000,
                                        exe_sha256="b"*64, memory_mib=None if t=="crun" else 256,
                                        block=n,samples=[sample],preparation=prep))
    return run


class MatrixReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = matrix_fixture(self.root)

    def test_pooled_quantiles_and_strict_wins(self):
        rendered = report.render(self.root)
        self.assertIn("| Bloodbox | 0.650 |",rendered)
        self.assertIn("| Launch | QEMU | 1.15× | 1/2 |",rendered)
        self.assertIn("| Shell | QEMU | 1.00× | 0/2 |",rendered)
        self.assertIn("| Bloodbox | 0.800 |",rendered)
        self.assertEqual(report.summary(range(1,21),True),19)
        self.assertIn("Other isolation models",rendered)
        self.assertIn("2.00",rendered)

    def test_integrity(self):
        path = self.root/"bloodbox-alpine.json"
        path.write_bytes(path.read_bytes()+b"\n")
        with self.assertRaisesRegex(ValueError,"sample file changed"):
            report.render(self.root)
        self.run["samples_sha256"].pop(path.name)
        save(self.root/"matrix.json",self.run)
        with self.assertRaisesRegex(ValueError,"result files"):
            report.render(self.root)

    def test_incomplete_or_reordered(self):
        for field,value in (("complete",False),("boots",3),("calls",True),
                            ("order",self.run["order"][::-1]),("tools",["qemu","qemu"])):
            with self.subTest(field=field):
                save(self.root/"matrix.json",{**self.run,field:value})
                with self.assertRaises(ValueError):
                    report.render(self.root)

    def test_independent_checkpoint_timings(self):
        legacy = report.render(self.root)
        self.assertIn("Bloodbox’s default save already includes those flushes.", legacy)
        path = self.root/"bloodbox-alpine.json"
        row = json.loads(path.read_bytes())

        def render(**changes):
            self.run["samples_sha256"][path.name] = save(path, {**row, **changes})
            save(self.root/"matrix.json", self.run)
            return report.render(self.root)

        # A separate VM can finish its durable save sooner than the other VM.
        with self.assertRaisesRegex(RuntimeError, "sync cannot finish before capture"):
            render(synced_us=[19]*4)
        text = render(checkpoint_timing="separate", synced_us=[19]*4)
        self.assertIn("Save with `durable=False`", text)
        self.assertIn("Restore and Stored use the durable snapshot", text)
        self.assertNotIn("already includes", text)
        for field in ("snapshot_us", "synced_us"):
            for samples in ([1]*3, [0]*4, [float("nan")]*4):
                with self.subTest(field=field, samples=samples), self.assertRaises(RuntimeError):
                    render(checkpoint_timing="separate", **{field: samples})
        with self.assertRaisesRegex(RuntimeError, "unexpected checkpoint timing"):
            render(checkpoint_timing="unknown")

    def test_reject_bad_observations_even_if_rehashed(self):
        path = self.root/"qemu-alpine.json"
        source = json.loads(path.read_bytes())
        for key,value in (("image","ubuntu"),("exec_us",[1]*3),("agent_us",[True]*4),
                          ("read_us",[float("nan")]*4),("synced_us",[19]*4),("memory_mib",128),
                          ("checkpoint_timing","separate")):
            with self.subTest(field=key):
                self.run["samples_sha256"][path.name] = save(path,{**source,key:value})
                save(self.root/"matrix.json",self.run)
                with self.assertRaises((ValueError,RuntimeError)):
                    report.render(self.root)


class DeveloperReport(unittest.TestCase):
    def test_profiles_and_omissions(self):
        record = task_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"dev.json"
            save(path,record)
            text = developer_report.render(path)
        self.assertIn("Bloodbox DAX",text)
        self.assertIn("3.500 / 3.500",text)
        self.assertIn("0.825 / 0.850",text)
        self.assertIn("8.00 / 8.00",text)
        self.assertIn("17.000",text)
        self.assertNotIn("17.000 / 17.000",text)
        self.assertIn("| Bloodbox DAX | First task | QEMU | 1.00× | 0/2 |",text)

    def test_identity_sampling_and_measurement_order(self):
        record = task_fixture()
        def invalid(change):
            trial = deepcopy(record)
            change(trial,trial["observations"][0],trial["observations"][0]["samples"][0])
            with self.assertRaises((RuntimeError, ValueError)):
                dev_tasks.validate(trial,complete=True)
        invalid(lambda r,o,s:r.update(complete=False))
        invalid(lambda r,o,s:r["observations"].pop())
        invalid(lambda r,o,s:r["observations"].reverse())
        invalid(lambda r,o,s:r.update(calls_per_boot=0))
        invalid(lambda r,o,s:o.update(exe_sha256="f"*64))
        invalid(lambda r,o,s:o.update(version="2"))
        invalid(lambda r,o,s:o.update(guest_uid=0))
        invalid(lambda r,o,s:o.update(memory_mib=4096))
        invalid(lambda r,o,s:o["preparation"].update(warm_task_us=[30]))
        invalid(lambda r,o,s:s.update(warm_task_us=[12]))
        invalid(lambda r,o,s:s.update(warm_loop_us=[10,20]))
        invalid(lambda r,o,s:s.update(first_task_us=float("inf")))
        invalid(lambda r,o,s:s.update(processes=0))
        invalid(lambda r,o,s:s.update(after_loop_pss_kib=True))
