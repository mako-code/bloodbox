"""Resumable, bounded guest-loopback TCP with no host listener."""
from http.client import IncompleteRead
import json
import subprocess
import time
import unittest
import uuid

from bloodbox import Box, AsyncBox, StreamTimeout, ToolError, ROOT

SERVER = ["python3","-u","-c","""
import socket,threading
s=socket.socket()
s.bind(('127.0.0.1',6012))
s.listen(32)
def work(c):
    try:
        with c:
            c.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,16384)
            c.sendall(b'start')
            while block:=c.recv(10240):
                c.sendall(block)
            c.sendall(b'end')
    except OSError: pass
while True:
    c,peer=s.accept()
    assert peer[0]=='127.0.0.1'
    threading.Thread(target=work,args=(c,),daemon=True).start()
"""]
PYTHON = unittest.skipUnless((ROOT/"build/python.sqfs").exists(),"make dev-images")


class Loopback(unittest.TestCase):
    def test_idle_and_invalid(self):
        with Box() as vm:
            self.assertEqual(vm.connections(),[])
            with self.assertRaises(TimeoutError):
                vm.connect(6499,timeout_ms=40)
            with self.assertRaises(ToolError):
                vm.connection(5).io()
            vm.connection(5).close()
            for port in (0,-1,65536,1.0,True):
                with self.assertRaises(ValueError):
                    vm.connect(port)
            for key in (0,-1,1<<48,True):
                with self.assertRaises(ValueError):
                    vm.connection(key)
                self.assertFalse(vm.call("connect",connection=key,port=4)["ok"])
            self.assertEqual(vm.connections(),[])

    @PYTHON
    def test_partial_frames_and_snapshots(self):
        name = "tcp"+uuid.uuid4().hex
        with Box("python", memory=128) as vm, vm.start_job(SERVER), vm.connect(6012) as c:
            self.assertEqual(c.readexactly(2),b"st")
            vm.mark()
            self.assertEqual(c.readexactly(3),b"art")
            c.sendall(b"before")
            self.assertEqual(c.readexactly(6),b"before")
            c.close()
            vm.rewind()
            vm.unmark()
            self.assertEqual(vm.connections(),[dict(connection=c.id,port=6012,sent=0,received=2,
                                                      read_eof=False,write_closed=False)])
            vm.snapshot(name)
            try:
                with vm.fork() as child:
                    other = child.connection(c.id)
                    self.assertEqual(other.readexactly(3),b"art")
                    other.sendall(b"child")
                    self.assertEqual(other.recv(5),b"child")
                    other.close()
                    self.assertEqual(child.connections(),[])
                self.assertEqual(c.readexactly(3),b"art")
                with self.assertRaises(StreamTimeout):
                    c.recv(1,timeout_ms=20)
                c.sendall("partial")
                with self.assertRaises(StreamTimeout) as err:
                    c.readexactly(12,timeout_ms=150)
                self.assertEqual(err.exception.partial,b"partial")
                self.assertTrue(c.shutdown_write().write_closed)
                with self.assertRaises(ToolError):
                    c.sendall(b"x")
                with self.assertRaises(IncompleteRead) as err:
                    c.readexactly(4)
                self.assertEqual(err.exception.partial,b"end")
                self.assertEqual(c.recv(),b"")
                self.assertTrue(vm.connections()[0]["read_eof"])
                vm.restore(name)
                self.assertEqual(c.readexactly(3), b"art")
                c.sendall("after")
                self.assertEqual(c.readexactly(5), b"after")
            finally:
                vm.delete(name)

    @PYTHON
    def test_duplex(self):
        data = bytes(range(256))*12289
        for kernel in [None]+(["ubuntu"] if (ROOT/"build/kernels/ubuntu/initrd").is_file() else []):
            opts = dict(kernel=kernel, memory=384 if kernel else 128)
            with self.subTest(kernel=kernel), Box("python",**opts) as vm, vm.start_job(SERVER), vm.connect(6012) as c:
                self.assertEqual(c.readexactly(5), b"start")
                self.assertEqual(c.io(wait_ms=0).data,b"")
                sent,received = 0, bytearray()
                deadline = time.monotonic()+50
                # Deliberately fill the guest TCP queues before reading back.
                for _ in range(10):
                    r = c.io(data[sent:sent+262144],wait_ms=2,receive=False)
                    sent += r.accepted
                    if r.accepted < 262144:
                        break
                self.assertLess(sent,len(data))
                while time.monotonic() < deadline:
                    payload = data[sent:sent+262144]
                    r = c.io(payload,wait_ms=100,limit=32167,shutdown=sent+len(payload)==len(data))
                    sent += r.accepted
                    received += r.data
                    if r.read_eof:
                        break
                self.assertTrue(r.read_eof)
                self.assertEqual(sent,len(data))
                self.assertEqual(len(received),len(data)+3)
                self.assertTrue(received == data+b"end")
                info, = vm.connections()
                self.assertEqual((info["sent"],info["received"]),(sent,8+sent))
                self.assertTrue(info["write_closed"] and info["read_eof"])

    @PYTHON
    def test_capacity(self):
        with Box("python",memory=128) as vm, vm.start_job(SERVER):
            streams = [vm.connect(6012) for _ in range(16)]
            self.assertEqual(len(vm.connections()),16)
            with self.assertRaises(ToolError):
                vm.connect(6012)
            tag = streams[0].id
            self.assertFalse(vm.call("connect",connection=tag,port=6012)["ok"])
            self.assertEqual(streams[0].readexactly(5),b"start")
            streams.pop(0).close()
            with vm.connect(6012) as more:
                self.assertEqual(more.readexactly(5),b"start")
            for c in streams:
                c.close()
            self.assertEqual(vm.connections(),[])

    @PYTHON
    def test_mcp(self):
        def call(name, **args):
            return {"method":"tools/call","params":{"name":name,"arguments":args}}
        reqs = [{"method":"initialize","params":{}},call("job_start",slot=1,argv=SERVER),
                call("connect",connection=1,port=6012,host="localhost"),
                call("connect",connection=1,port=6012),
                call("stream",connection=1,limit=5,wait_ms=3000),
                call("stream",connection=1,stdin="abc",receive=False),
                call("stream",connection=1,wait_ms=1000),
                call("connections"),call("disconnect",connection=1),call("connections")]
        rows=subprocess.run([ROOT/"bloodbox","mcp","python"],cwd=ROOT, timeout=30, check=True,
                input="".join(json.dumps(dict(jsonrpc="2.0",id=i,**q))+"\n" for i,q in enumerate(reqs)),
                capture_output=True,text=True,env={"BLOODBOX_MEMORY_MIB":"128"})
        replies=[json.loads(r) for r in rows.stdout.splitlines()]
        self.assertEqual(replies[2]["error"]["code"], -32602)
        def output(i):
            return json.loads(replies[i]["result"]["content"][0]["text"])
        self.assertEqual(output(4)["stdout"],"start")
        self.assertEqual(output(5)["input_bytes"],3)
        self.assertEqual(output(6)["stdout"],"abc")
        self.assertEqual(output(7)["connections"][0]["received"],8)
        self.assertEqual(output(9)["connections"],[])


@PYTHON
class AsyncLoopback(unittest.IsolatedAsyncioTestCase):
    async def test_resumable(self):
        async with AsyncBox("python",memory=128) as vm, await vm.start_job(SERVER), await vm.connect(6012) as c:
            self.assertEqual(await c.readexactly(5),b"start")
            await c.sendall(b"\xff\0")
            async with await vm.fork() as branch:
                conn = branch.connection(c.id)
                self.assertEqual(await conn.readexactly(2),b"\xff\0")
                self.assertEqual((await branch.connections())[0]["received"],7)
            self.assertEqual(await c.readexactly(2),b"\xff\0")
            await c.shutdown_write()
            self.assertEqual(await c.readexactly(3),b"end")
            self.assertEqual(await c.recv(),b"")
