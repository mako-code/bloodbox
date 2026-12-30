"""Wave scheduling, cancellation and ownership in single-VM parallel calls."""
import asyncio
import base64
import sys
import unittest

from bloodbox import AsyncBox, Box, ROOT, ToolError


class Parallel(unittest.TestCase):
    def test_wave_results_and_cleanup(self):
        with Box(memory=128) as vm:
            vm.checked("exec", cmd="mkdir folder")
            # A serial implementation deadlocks on the first two commands.
            # Redirection can create an empty file before the writer runs.
            # Wait for the short, single-write message itself.
            result = vm.parallel([
                {"cmd": "echo x >a; while ! test -s b; do sleep .01; done; cat b", "cwd": "folder"},
                "while ! test -s folder/a; do sleep .01; done; echo y >folder/b; cat folder/a",
                {"argv": ["sh", "-c", 'printf %s "$WORD"; cat'], "env": {"WORD": "sample"}, "stdin": b"\0"},
                "exit 27", "printf end"], concurrency=2, base64=True)
            self.assertEqual([base64.b64decode(r["stdout"]) for r in result],
                             [b"y\n", b"x\n", b"sample\0", b"", b"end"])
            self.assertEqual([r["code"] for r in result], [0, 0, 0, 27, 0])
            self.assertEqual([r["ok"] for r in result], [True, True, True, False, True])
            r = vm.parallel(["echo started; sleep 40", "echo other"], timeout_ms=200)
            self.assertTrue(r[0]["timed_out"], r)
            self.assertEqual(r[0]["code"], 124)
            self.assertEqual(r[1]["stdout"], "other\n")
            vm.checked("exec", cmd="! pidof sleep")
            with vm.start_job("sleep 600", slot=2) as kept:
                with self.assertRaises(ToolError):
                    vm.parallel(["sleep 30", "true"])
                self.assertTrue(kept.poll()["running"])
                vm.parallel(["true"], concurrency=1)
            r = vm.parallel(["head -c 100000 /dev/zero; printf abc"], limit=3)
            self.assertEqual(r[0]["stdout"], "abc")
            self.assertEqual(r[0]["stdout_total_bytes"], 100003)
            with self.assertRaises(ValueError):
                vm.parallel(["true"], first_slot=8, concurrency=2)
            with self.assertRaises(ValueError):
                vm.parallel([{"cmd": "true", "slot": 3}])

    def test_async_service(self):
        async def service():
            async with AsyncBox() as vm:
                async with await vm.start_job("sleep 20", slot=8) as kept:
                    result = await vm.parallel(["printf first", "printf second"])
                    self.assertEqual([r["stdout"] for r in result], ["first", "second"])
                    self.assertTrue((await kept.poll())["running"])
                    with self.assertRaises(TimeoutError):
                        await kept.wait(5)
                self.assertTrue(kept.closed)
        asyncio.run(service())

    @unittest.skipUnless((ROOT/("macos/build/images/docker.img" if sys.platform == "darwin" else
                               "build/docker.sqfs")).exists(), "build the guest Docker image")
    def test_docker_concurrent(self):
        with Box("docker", docker=True, memory=1536, cpus=4) as vm:
            engine = vm.containers
            image = engine.load("alpine")
            r = engine.run_many(image, ["echo first", "echo second", "exit 19", "echo last"],
                                concurrency=3, read_only=True, user="1000:1000", memory=48)
            self.assertEqual([x["stdout"] for x in r], ["first\n", "second\n", "", "last\n"], r)
            self.assertEqual([x["code"] for x in r], [0, 0, 19, 0])
            with engine.start(image, "sleep 600") as keep:
                response = engine.run_many(image, ["sleep 30", "sleep 30"], timeout_ms=2500)
                self.assertTrue(all(x["timed_out"] for x in response))
                self.assertEqual([x["ID"] for x in engine.list(all=True)], [keep.id[:12]])
            self.assertEqual(engine.list(all=True), [])
