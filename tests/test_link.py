"""Private Ethernet between independent KVMs, snapshots and bounded execution."""
import asyncio
import hashlib
import socket
import subprocess
import time
import unittest
import uuid

from bloodbox import AsyncBox, Box, Link, ROOT, Snapshot, System, Volume
from system_net import serve_once

PYTHON = unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
ALPINE = ROOT/"build/systems/alpine.ext4"
SERVER = ["python3", "-m", "http.server", "8077", "--bind", "0.0.0.0"]
GET = "wget -qO- http://10.77.0.1:8077/blob"


def name():
    return "link-" + uuid.uuid4().hex


def delete(artifact):
    if artifact in type(artifact).list():
        artifact.delete()


@unittest.skipUnless((ROOT/"build/vmlinux-link").exists(), "make link")
class LinkTests(unittest.TestCase):
    def test_isolation_and_lifecycle(self):
        with Link() as pair:
            self.assertEqual(pair.left.peer, pair.right.address)
            self.assertEqual(pair.right.peer, pair.left.address)
            with self.assertRaises(ValueError):
                Box("docker", docker=True, link=pair.left)
            with self.assertRaises(ValueError):
                Box(memory=32, link=pair.left)
            with Box(link=pair.left) as a, Box(link=pair.right) as b:
                with self.assertRaises(ValueError):
                    Box(link=pair.left)
                for i, vm in enumerate([a, b], 1):
                    info = vm.info()
                    self.assertTrue(info["network"])
                    self.assertEqual(info["link_side"], i)
                    out = vm.checked("exec", cmd="ip -4 route; cat /sys/class/net/eth0/address")["stdout"]
                    self.assertIn(f"10.77.0.{i}", out)
                    self.assertIn(f"02:bb:00:00:00:0{i}", out)
                    self.assertNotIn("default", out)
                    with self.assertRaises(ValueError):
                        vm.template(warmup=":")
                a.pause()
                old = a.info()["rx_packets"]
                # ARP resolution while the peer is paused cannot alter its RAM.
                b.exec("echo hi | nc -u -w 1 10.77.0.1 9077", timeout_ms=1000)
                b.advance(100)
                self.assertGreater(b.info()["tx_packets"], 0)
                self.assertEqual(a.info()["rx_packets"], old)
                a.resume()
                a.advance(100)
                self.assertGreater(a.info()["rx_packets"], old)
                with a.keep_running():
                    with self.assertRaises(ValueError):
                        with a.keep_running():
                            pass
                    self.assertTrue(a.exec("true")["ok"])
                with self.assertRaises(ValueError):
                    a.advance(0)
                with self.assertRaises(ValueError):
                    a.keep_running(slice_ms=0)
        with Box() as vm:
            self.assertFalse(vm.info()["network"])
            self.assertEqual(vm.info()["link_side"], 0)
            self.assertEqual(vm.checked("exec", cmd="ls /sys/class/net")["stdout"].strip(), "lo")
        # No stream, seqpacket or named socket can be passed as a private link.
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with left, right:
            result = subprocess.run(["build/bloodbox", "serve", "alpine"], input=b"", cwd=ROOT,
                                    capture_output=True, timeout=5, pass_fds=(left.fileno(),),
                                    env={"BLOODBOX_LINK_SIDE": "1", "BLOODBOX_LINK_FD": str(left.fileno())})
            self.assertNotEqual(result.returncode, 0)

    @PYTHON
    def test_concurrent_requests(self):
        data = bytes(range(256)) * 16384
        digest = hashlib.sha256(data).hexdigest()
        with Link() as pair, Box("python", link=pair.left, memory=192, cpus=2) as server, \
                Box(link=pair.right, memory=128, cpus=2) as client:
            server.put("blob", data)
            with server.start_job(SERVER) as job:
                server.wait_port(8077)
                with server.keep_running(slice_ms=25):
                    results = client.parallel([GET+" | sha256sum"]*4, timeout_ms=60000)
                    for result in results:
                        self.assertTrue(result["ok"], result)
                        self.assertEqual(result["stdout"].split()[0], digest)
                self.assertTrue(job.poll()["running"])
                self.assertGreater(server.info()["tx_packets"], 1800)
                self.assertGreater(client.info()["rx_packets"], 1800)

    @PYTHON
    def test_backpressure_and_pause(self):
        # Give the transmit side only a small bounded socket queue. Verify
        # that a long pause and subsequent refill do not lose any bytes.
        data = bytes(range(251)) * 65536
        digest = hashlib.sha256(data).hexdigest()
        with Link() as pair, Box("python", link=pair.left, memory=192) as a, \
                Box(link=pair.right, memory=128) as b:
            a.put("blob", data)
            with a.start_job(SERVER):
                a.wait_port(8077)
                with a.keep_running(slice_ms=20), b.start_job(GET + " | sha256sum") as job:
                    limit = time.monotonic() + 10
                    while b.info()["rx_packets"] < 15 and time.monotonic() < limit:
                        b.advance(5)
                    self.assertGreaterEqual(b.info()["rx_packets"], 15)
                    b.pause()
                    before = b.info()["rx_packets"]
                    a.advance(150)
                    self.assertEqual(before, b.info()["rx_packets"])
                    b.resume()
                    result = job.wait(timeout_ms=30000)
                    self.assertEqual(result["code"], 0, result)
                    self.assertEqual(result["stdout"].split()[0], digest)
                for vm in (a, b):
                    self.assertEqual(vm.info()["dropped_packets"], 0)

    @PYTHON
    def test_snapshot_reconnect(self):
        with Link() as first, Box("python", link=first.left, memory=192) as server, \
                Box(link=first.right) as client:
            server.write("blob", "before")
            with server.start_job(SERVER):
                server.wait_port(8077)
                snap = server.begin_snapshot(name()).result()
                self.addCleanup(delete, snap)
                self.assertEqual(snap.link_side, 1)
                self.assertIn(snap, server.snapshots())
                self.assertIn(snap, Snapshot.list("python"))
                with server.fork() as detached:
                    self.assertFalse(detached.info()["network"])
                    self.assertEqual(detached.info()["link_side"], 1)
                    self.assertEqual(detached.http(8077, "/blob").text, "before")
                    detached.advance(100)
                    self.assertEqual(detached.exec("cat /sys/class/net/eth0/carrier")["stdout"], "0\n")
                with server.template() as seed:
                    for source in [snap, seed]:
                        with Link() as pair:
                            with self.assertRaises(ValueError):
                                source.branch(link=pair.right)
                            with source.branch(link=pair.left) as branch, Box(link=pair.right) as peer:
                                self.assertTrue(branch.info()["network"])
                                branch.write("blob", "branch")
                                with branch.keep_running():
                                    self.assertEqual(peer.checked("exec", cmd=GET)["stdout"], "branch")
                                branch.rewind()
                                self.assertEqual(branch.http(8077, "/blob").text, "before")
                server.mark()
                server.write("blob", "parent")
                with server.keep_running():
                    self.assertEqual(client.checked("exec", cmd=GET)["stdout"], "parent")
                server.rewind()
                with server.keep_running():
                    self.assertEqual(client.checked("exec", cmd=GET)["stdout"], "before")

    @PYTHON
    @unittest.skipUnless((ROOT/"build/kernels/ubuntu/.built").exists(), "make compat")
    def test_async_and_stock_kernel(self):
        async def run():
            with Link() as pair:
                async with AsyncBox("python", link=pair.left, kernel="ubuntu") as host, \
                        AsyncBox(link=pair.right, kernel="ubuntu") as peer:
                    await host.write("blob", "shared")
                    async with await host.start_job(SERVER):
                        await host.wait_port(8077)
                        async with host.keep_running():
                            self.assertEqual((await peer.checked("exec", cmd=GET))["stdout"], "shared")
                        async with await peer.template() as seed:
                            async with await seed.branch() as vm:
                                self.assertFalse((await vm.info())["network"])
                        await peer.advance(5)
                        async with host.keep_running():
                            task = asyncio.create_task(peer.exec("sleep 120", timeout_ms=100000))
                            await asyncio.sleep(.05)
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                        self.assertTrue(peer.closed)
        asyncio.run(run())

    @unittest.skipUnless(ALPINE.exists() and (ROOT/"build/vmlinux-system").exists(), "make systems")
    def test_system_and_agent(self):
        disk = Volume.import_raw(name(), ALPINE)
        self.addCleanup(delete, disk)
        with Link() as pair, System(disk, kernel=None, link=pair.left) as server, \
                Box(link=pair.right) as client:
            server.expect(b"bb# ", timeout_ms=30000)
            self.assertTrue(server.info()["network"])
            result = server.shell(serve_once(8077, "serial"))
            self.assertTrue(result["ok"], result)
            server.console("sleep 0.1; echo ACTIVITY\n", wait_ms=1)
            with server.keep_running() as console:
                self.assertEqual(client.checked("exec", cmd="nc -w 2 peer 8077 </dev/null")["stdout"], "serial\n")
                deadline = time.monotonic() + 2
                log = b""
                while b"ACTIVITY" not in log and time.monotonic() < deadline:
                    time.sleep(.015)
                    log += console.read()
                self.assertIn(b"ACTIVITY", log)
                self.assertEqual(console.dropped_bytes, 0)
            snap = server.begin_snapshot(name()).result()
            self.addCleanup(delete, snap)
            self.assertTrue(snap.system)
            self.assertIn(snap, server.snapshots())
            with snap.branch() as child:
                self.assertFalse(child.info()["network"])
                self.assertEqual(child.shell("cat /root/blob")["stdout"], "serial\n")
