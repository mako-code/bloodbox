"""Use the engine in a disposable guest. No host Docker installation."""
import sys
import unittest

from bloodbox import Box, ROOT

MAC = sys.platform == "darwin"
READY = (ROOT / "macos/build/images/docker.img").exists() if MAC else all(
    (ROOT / "build" / k).is_file() for k in ("vmlinux-containers", "initrd-containers", "docker.sqfs"))


class PortableDocker(unittest.TestCase):
    def test_explicit_engine(self):
        for value in (True, "true", 1):
            with self.assertRaises(ValueError):
                Box("alpine", docker=value)
        if MAC:
            with self.assertRaises(ValueError):
                Box("docker")

    @unittest.skipUnless(READY, "build the guest Docker image")
    def test_facade_and_live_template(self):
        with Box("docker", docker=True, checkpoints=True, snapshot=True if MAC else None) as vm:
            engine = vm.containers
            self.assertTrue(vm.info()["docker"])
            self.assertEqual(str(engine.info()["CgroupVersion"]), "2")
            image = engine.load("alpine")
            self.assertTrue(engine.images())
            result = engine.run(image, "cat", stdin=b"hello\0world", memory=48)
            self.assertEqual(result["stdout"], "hello\0world")
            with engine.start(image, "echo original >/x; exec sleep 120") as container:
                # The start call can return while the entrypoint is starting.
                self.assertEqual(container.exec("while [ ! -s /x ]; do sleep .01; done; cat /x")["stdout"],
                                 "original\n")
                with vm.savepoint():
                    self.assertTrue(container.exec("echo changed >/x")["ok"])
                    self.assertEqual(container.exec("cat /x")["stdout"], "changed\n")
                self.assertEqual(container.exec("cat /x")["stdout"], "original\n")
                with vm.template() as seed, seed.branch() as branch:
                    self.assertTrue(branch.info()["docker"])
                    cloned = branch.containers.get(container.id)
                    self.assertEqual(cloned.exec("cat /x")["stdout"], "original\n")
                    self.assertTrue(cloned.exec("echo clone >/x")["ok"])
                    self.assertEqual(cloned.exec("cat /x")["stdout"], "clone\n")
                self.assertEqual(container.exec("cat /x")["stdout"], "original\n")
            self.assertFalse(engine.list())

    @unittest.skipUnless(READY, "build the guest Docker image")
    def test_waves_and_deadline(self):
        with Box("docker", docker=True, checkpoints=True, snapshot=True if MAC else None) as vm:
            engine = vm.containers
            image = engine.load("alpine")
            if MAC and not vm.info().get("background_jobs"):
                self.skipTest("update the guest for parallel commands")
            results = engine.run_many(image, [f"echo {i}" for i in range(5)], concurrency=2)
            self.assertEqual([r["stdout"] for r in results],[f"{i}\n" for i in range(5)])
            result = engine.run(image, "sleep 30", timeout_ms=1000)
            self.assertTrue(result["timed_out"],result)
            self.assertFalse(engine.list())
