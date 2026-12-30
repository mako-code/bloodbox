"""Checked Docker-in-KVM operations. Never invokes a host container engine."""
import json
from pathlib import Path
import unittest
import uuid

from bloodbox import Box, ROOT

ENGINE = all((ROOT / "build" / k).is_file()
             for k in ("vmlinux-containers", "initrd-containers", "docker.sqfs"))


@unittest.skipUnless(ENGINE, "run make containers for the offline Docker guest")
class GuestDocker(unittest.TestCase):
    def test_explicit_engine(self):
        with Box("docker") as ordinary:
            ordinary.checked("exec", cmd="test ! -e /run/docker.sock")
            self.assertFalse(json.loads(ordinary.checked("info")["stdout"])["docker"])
            with self.assertRaises(RuntimeError):
                _ = ordinary.containers

    def test_daemon_resources_and_live_branching(self):
        with Box("docker", cpus=4, docker=True) as vm:
            engine = vm.containers
            info = engine.info()
            self.assertEqual(info["Driver"], "overlay2")
            self.assertEqual(str(info["CgroupVersion"]), "2")
            self.assertEqual(info["NCPU"], 4)
            self.assertEqual(info["Name"], "bloodbox")
            alpine = engine.load("alpine")
            ubuntu = engine.load("ubuntu")
            for image, name in [(alpine, "alpine"), (ubuntu, "ubuntu")]:
                r = engine.run(image, '. /etc/os-release; printf "%s|" "$ID"; cat', stdin="data")
                self.assertEqual((r["code"], r["stdout"]), (0, name + "|data"), r)
            r = engine.run(alpine, "cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/cpu.max "
                           "/sys/fs/cgroup/pids.max; grep NoNewPrivs /proc/self/status",
                           cpus=1, memory=64, pids=20)
            self.assertEqual(r["stdout"].split(), ["67108864", "100000", "100000", "20",
                                                   "NoNewPrivs:", "1"], r)
            r = engine.run(ubuntu, ["id", "-u"], user="1000:1000", read_only=True)
            self.assertEqual(r["stdout"].strip(), "1000", r)
            name = "docker-" + uuid.uuid4().hex
            with engine.start(alpine, "echo alive; exec sleep 600", name="worker") as worker:
                self.assertEqual(worker.logs()["stdout"], "alive\n")
                self.assertEqual(len(engine.list()), 1)
                self.assertEqual(worker.inspect()["HostConfig"]["NetworkMode"], "none")
                self.assertTrue(worker.exec("echo before > /file")["ok"])
                worker.pause()
                self.assertTrue(worker.inspect()["State"]["Paused"])
                worker.resume()
                vm.trim()
                vm.snapshot(name)
                try:
                    vm.mark()
                    self.assertTrue(worker.exec("echo after > /file")["ok"])
                    self.assertEqual(worker.exec("cat /file")["stdout"], "after\n")
                    vm.rewind()
                    self.assertEqual(worker.exec("cat /file")["stdout"], "before\n")
                    vm.unmark()
                    with vm.fork() as child:
                        other = child.containers.get(worker.id)
                        self.assertTrue(other.exec("echo child > /file")["ok"])
                        self.assertEqual(other.exec("cat /file")["stdout"], "child\n")
                    self.assertEqual(worker.exec("cat /file")["stdout"], "before\n")
                    self.assertTrue(worker.exec("echo replaced > /file")["ok"])
                    vm.restore(name)
                    self.assertEqual(worker.exec("cat /file")["stdout"], "before\n")
                    self.assertTrue(vm.exec("sleep 30", timeout_ms=50)["timed_out"])
                    self.assertTrue(worker.inspect()["State"]["Running"])
                finally:
                    vm.call("delete", name=name)
            self.assertEqual(engine.list(), [])

    def test_build_mounts_limits_and_cleanup(self):
        from bloodbox import Volume
        volume = Volume.create("docker-" + uuid.uuid4().hex, 128)
        self.addCleanup(volume.delete)
        with Box("docker", docker=True, memory=1536, cpus=4, volume=volume) as vm:
            engine = vm.containers
            alpine = engine.load("alpine")
            vm.checked("exec", cmd="mkdir demo")
            vm.write("demo/Dockerfile", f"""FROM {alpine}
ARG GREETING
COPY run.sh /run.sh
RUN test -s /run.sh && echo "$GREETING" > /message
ENTRYPOINT ["/bin/sh", "/run.sh"]
""")
            vm.write("demo/run.sh", 'cat /message; cat /workspace/in; cp /workspace/in /data/out\n')
            built = "bloodbox/application:local"
            reply = engine.build(built, context="demo", build_args={"GREETING":"hello from build"})
            self.assertTrue(reply["ok"], reply)
            self.assertIn("bloodbox/application", {r["Repository"] for r in engine.images()})
            vm.write("in", "guest-only")
            response = engine.run(built, user="1000:1000", read_only=True, workspace="ro", data="rw")
            self.assertEqual(response["stdout"], "hello from build\nguest-only", response)
            self.assertTrue(response["ok"], response)
            locked = engine.run(alpine, "echo nope >in", workspace="ro", user="1000")
            self.assertFalse(locked["ok"])
            self.assertEqual(vm.read("in"), "guest-only")
            self.assertEqual(vm.exec("cat /data/out")["stdout"], "guest-only")
            with engine.start(alpine, "exec sleep 300", name="keep") as keep:
                bad = engine.run(alpine, "sleep 300", name="timed-out", timeout_ms=2000)
                self.assertTrue(bad["timed_out"], bad)
                self.assertEqual([r["Names"] for r in engine.list(all=True)], ["keep"])
                self.assertTrue(keep.inspect()["State"]["Running"])
                self.assertEqual(keep.stats()["Name"], "keep")
                keep.restart()
                self.assertTrue(keep.exec("true")["ok"])
            with engine.start(alpine, "exec sleep 300") as job:
                timeout = job.exec("sleep 300", timeout_ms=800, remove_on_timeout=True)
                self.assertTrue(timeout["timed_out"])
            self.assertEqual(engine.list(all=True), [])
            engine.remove_image(built)
            with self.assertRaises(ValueError):
                engine.run(alpine, "true", workspace="/home")
            saved = Volume("result-" + uuid.uuid4().hex)
            vm.save_volume(saved.name)
            self.addCleanup(saved.delete)
        with Box("ubuntu", volume=saved) as independent:
            self.assertEqual(independent.exec("cat /data/out")["stdout"], "guest-only")
