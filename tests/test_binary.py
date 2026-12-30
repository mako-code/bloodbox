"""Shared binary frames and the portable JSON codec have the same guest semantics."""
from concurrent.futures import ThreadPoolExecutor
import unittest

from bloodbox import Box, AsyncBox, ROOT, ToolError

KERNELS = [None] + (["ubuntu"] if (ROOT / "build/kernels/ubuntu/initrd").is_file() else [])


class Binary(unittest.TestCase):
    def test_pipes_and_shared_memory(self):
        for kernel in KERNELS:
            for transport in ("pipe", "shared"):
                with self.subTest(kernel=kernel, transport=transport), Box(kernel=kernel, transport=transport) as vm:
                    data = bytes(range(256))*1024
                    vm.checked("exec", cmd="mkdir repo")
                    result = vm.exec_bytes(["sh","-c",'printf %s "$PWD:$TAG" >state; cat >a; '
                                           'cat a; cat a >&2; exit 42'],
                                           cwd="repo", env={"TAG":"🐛"}, stdin=data)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["code"],42)
                    self.assertTrue(result["stdout"] == result["stderr"] == data)
                    self.assertEqual(vm.read("repo/state"),"/workspace/repo:🐛")
                    self.assertTrue(vm.read("repo/a",binary=True) == data)
                    self.assertTrue(vm.write("x",data)["ok"])
                    self.assertEqual(vm.read("x",offset=len(data)-2,binary=True), b"\xfe\xff")
                    with self.assertRaises(ValueError):
                        vm.read("x",limit=len(data)-1,binary=True)
                    with self.assertRaises(ToolError):
                        vm.read("absent",binary=True)
                    with self.assertRaises(ToolError):
                        vm.write("x",data+b"x")
                    self.assertTrue(vm.read("x",binary=True) == data)
                    short = vm.exec_bytes("cat x; cat x >&2", limit=11, capture="head_tail")
                    self.assertEqual(short["stdout"], data[:5]+data[-6:])
                    self.assertEqual(short["stderr"], short["stdout"])
                    self.assertEqual((short["stdout_total_bytes"],short["stderr_total_bytes"]),(len(data),)*2)
                    self.assertTrue(vm.exec_bytes("sleep 10", timeout_ms=100)["timed_out"])
                    vm.pause()
                    self.assertFalse(vm.exec_bytes(":")["ok"])
                    vm.resume()
                    self.assertEqual(vm.exec_bytes("echo alive")["stdout"], b"alive\n")

    def test_header_validation_and_reply_ownership(self):
        with Box(transport="shared") as vm:
            # Exercise the private framing directly with invalid metadata.
            # The next request must still be a distinct, ordinary exchange.
            rpc = vm._rpc
            for header, body in [(b"?", b""), (b'{"op":"exec","cmd":"echo hi"}', b"a"*262145),
                                 (b'{"op":"read","path":"x"}', b"data"),
                                 (b'{"op":"stop"}', b""), (b'{"op":"write","path":"x","data":"x"}', b"y"),
                                 (b'{"op":"stream","connection":1,"stdin_base64":true}', b"y")]:
                self.assertFalse(rpc.binary(vm.process,"exec",header,body)["ok"])
                self.assertTrue(vm.call("ping")["ok"])
            self.assertFalse(vm.call("read",path="x")["ok"])
            def echo(i):
                payload = bytes([i]) * (128*1024+i)
                return vm.exec_bytes(["cat"], stdin=payload)["stdout"]
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(echo,range(1,33)))
            for i, body in enumerate(results,1):
                self.assertTrue(body == bytes([i])*(128*1024+i))
            self.assertEqual(vm.batch([{"op":"exec", "cmd":"echo ok"}])[0]["stdout"], "ok\n")
            self.assertEqual(vm.exec_bytes("echo end")["stdout"],b"end\n")


class AsyncBinary(unittest.IsolatedAsyncioTestCase):
    async def test_binary_exec(self):
        async with AsyncBox() as vm:
            result = await vm.exec_bytes("cat",stdin=b"x\0\xff")
            self.assertEqual(result["stdout"],b"x\0\xff")
