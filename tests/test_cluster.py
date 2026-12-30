"""Cross-VM checkpoints must capture the network as well as each guest."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import select
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid

from bloodbox import Cluster, ROOT, ToolError
from sdk.switch import Switch
from system_net import serve_once
if sys.platform == "linux":
    from bloodbox import ClusterSnapshot, Snapshot, Volume


def mac(i):
    return b"\x02\xbb\0\0\0" + bytes([i])


def new_name():
    return "group-" + uuid.uuid4().hex


def cleanup(item):
    if item in type(item).list():
        item.delete()


def frame(source, destination, n=0):
    return destination + source + b"\x08\0" + n.to_bytes(4, "big") + bytes([n % 251]) * 9000


@unittest.skipUnless(sys.platform == "linux", "Linux Unix datagram cursor")
class SwitchTests(unittest.TestCase):
    def take(self, sock):
        self.assertTrue(select.select([sock], [], [], 3)[0], "missing frame")
        return sock.recv(9019)

    def test_in_flight_both_directions(self):
        for size in (2, 3, 32):
            with self.subTest(size=size):
                wire = Switch(size)
                self.addCleanup(wire.close)
                a, b = wire._machines[0], wire._machines[-1]
                x, y = (mac(1), mac(2)) if size == 2 else (mac(3), mac(size+2))
                # The host can cap SO_SNDBUF below our requested limit.
                count = min(64, max(1, a.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) // 24576))
                with wire.stopped():
                    for i in range(count):
                        a.send(frame(x, y, i))
                        b.send(frame(y, x, i))
                    queued = wire.capture()
                    self.assertEqual(queued, wire.capture())
                    self.assertEqual(queued.packets, 2 * count)
                    self.assertEqual(queued.bytes, 2 * count * 9018)
                for j in range(4):
                    if j:
                        with wire.stopped():
                            wire.restore(queued)
                    for i in range(count):
                        self.assertEqual(self.take(a), frame(y, x, i))
                        self.assertEqual(self.take(b), frame(x, y, i))
                with wire.stopped():
                    self.assertEqual(wire.capture().packets, 0)
                wire.close()

    def test_source_and_destination(self):
        wire = Switch(4)
        self.addCleanup(wire.close)
        a, b, c, d = wire._machines
        a.send(b"x" * 13)
        a.send(frame(mac(4), mac(6)))
        a.send(frame(mac(3), mac(9)))
        a.send(frame(mac(3), mac(3)))
        uni, group = frame(mac(3), mac(4)), frame(mac(3), b"\xff" * 6)
        a.send(uni)
        a.send(group)
        self.assertEqual(self.take(b), uni)
        for port in (b, c, d):
            self.assertEqual(self.take(port), group)
        with wire.stopped():
            state = wire.capture()
            self.assertEqual((state.forwarded, state.dropped, state.packets), (4, 4, 0))

    def test_backpressure_and_partial_broadcast(self):
        wire = Switch(3)
        self.addCleanup(wire.close)
        a, b, c = wire._machines
        wire._ports[1].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 24576)
        data = [frame(mac(3), mac(4), i) for i in range(10)]
        group = frame(mac(3), b"\xff" * 6, 11)
        # Fill one output port. Only the second recipient can receive the
        # broadcast until that first guest starts reading.
        entered = 0
        with wire.stopped():
            for packet in data:
                try:
                    wire._ports[1].send(packet)
                except BlockingIOError:
                    break
                entered += 1
            self.assertGreater(entered, 0)
            self.assertLess(entered, len(data))
            a.send(group)
            for packet in data[entered:]:
                a.send(packet)
        self.assertEqual(self.take(c), group)
        with wire.stopped():
            point = wire.capture()
            self.assertEqual(point.pending[0], (group, (1,)))
        for i in range(5):
            if i:
                with wire.stopped():
                    wire.restore(point)
            for expected in [*data[:entered], group, *data[entered:]]:
                self.assertEqual(self.take(b), expected)
            with wire.stopped():
                self.assertEqual(wire.capture().packets, 0)
            self.assertFalse(select.select([c], [], [], 0)[0])


@unittest.skipUnless(sys.platform == "linux" and (ROOT/"build/vmlinux-link").exists(), "make link")
class ClusterTests(unittest.TestCase):
    def test_names_and_guards(self):
        for size in (True, 1, 33, 2.0):
            with self.assertRaises(ValueError):
                Cluster(size)
        with Cluster() as group:
            with self.assertRaises(ValueError):
                group.add("../a")
            with self.assertRaises(ValueError):
                group.add("a", link=None)
            a = group.add("a")
            with self.assertRaises(ValueError):
                group.add("a")
            with self.assertRaises(ValueError):
                group.mark()
            b = group.add("b")
            with self.assertRaises(ValueError):
                group.add("c")
            self.assertEqual(group.names, ("a", "b"))
            self.assertEqual(group.address("b"), "10.77.0.2")
            b.mark()
            with self.assertRaises(ToolError):
                group.mark()
            a.mark()  # the partial group mark on a has been undone
            a.unmark()
            b.unmark()
            b.pause()
            with self.assertRaises(ValueError):
                group.mark()
            b.resume()
            group.mark()
            for op in ("mark", "rewind", "unmark", "pause", "stop", "boot", "park", "restore"):
                with self.assertRaises(ValueError):
                    a.call(op)
            with self.assertRaises(ValueError):
                group.mark()
            group.rewind()
            group.unmark()
            with self.assertRaises(ValueError):
                group.rewind()
        self.assertTrue(a.closed and b.closed)
        group.close()
        with self.assertRaises(RuntimeError):
            group.add("d")

    def test_attempt_and_failure_containment(self):
        with Cluster(3) as group:
            members = [group.add(name) for name in ("red", "green", "blue")]
            for vm in members:
                vm.write("token", "0")
            for keep, fail in ((False, False), (True, True), (True, False)):
                try:
                    with group.attempt() as scope:
                        for vm in members:
                            vm.write("token", "1")
                        with self.assertRaises(ValueError):
                            group.unmark()
                        if keep:
                            scope.commit()
                        if fail:
                            raise LookupError("failed after commit request")
                except LookupError:
                    if not fail:
                        raise
                self.assertEqual([vm.read("token") for vm in members], ["1" if keep and not fail else "0"] * 3)
            group.mark()
            with patch.object(members[1], "_exchange", side_effect=lambda op, args:
                              dict(ok=True, stdout='{"state":"ready"}') if op == "info" else dict(ok=False)):
                with self.assertRaises(ToolError):
                    group.rewind()
            self.assertTrue(all(vm.closed for vm in members))

    def test_switched_identity_and_single_member_snapshot(self):
        with Cluster(8) as group:
            for i in range(8):
                vm = group.add(f"member-{i+1}")
                address = group.address(f"member-{i+1}")
                self.assertEqual(address, f"10.77.0.{i+3}")
                text = vm.checked("exec", cmd="ip -4 route; cat /sys/class/net/eth0/address")["stdout"]
                self.assertIn(address, text)
                self.assertNotIn("default", text)
                self.assertIn(mac(i+3).hex(":"), text)
            snap = vm.begin_snapshot("member-" + uuid.uuid4().hex).result()
            try:
                self.assertIn(snap, Snapshot.list("alpine"))
                self.assertEqual(snap.link_side, 10)
                with snap.branch() as single:
                    self.assertFalse(single.info()["network"])
                    self.assertEqual(single.info()["link_side"], 10)
            finally:
                snap.delete()
            with group.template() as template:
                with self.assertRaises(ValueError):
                    template.branch(workers=0)
                with template.branch(workers=4) as child:
                    self.assertEqual(child.names, group.names)
                    self.assertEqual(child.network()["addresses"], group.network()["addresses"])
            with self.assertRaises(RuntimeError):
                template.branch()

    def test_failed_branch_releases_other_members(self):
        with Cluster(3) as group:
            for i in range(3):
                group.add(f"n{i}")
            with group.template() as seed:
                before = len(os.listdir("/proc/self/fd"))
                with patch.object(seed._seeds["n1"], "branch", side_effect=ValueError("test")):
                    with self.assertRaisesRegex(ValueError, "test"):
                        seed.branch()
                self.assertEqual(len(os.listdir("/proc/self/fd")), before)
                with seed.branch() as child:
                    self.assertEqual(child.names, seed.names)

    @unittest.skipUnless((ROOT/"build/python.sqfs").exists(), "make dev-images")
    def test_established_tcp_and_unread_udp(self):
        # UDP has no retransmission. Both protocols must survive without
        # opening replacement sockets or advancing the receiver before capture.
        def cell(vm, source):
            return vm.checked("python", source=source, timeout_ms=5000)["stdout"]

        def receive(g, tag):
            peer = g["server"]
            # Stop the client, then receive the original datagrams exactly once.
            answer = cell(peer, """
for i in range(8):
    data, addr = u.recvfrom(8192)
    assert data == bytes([i]) * 8000, (len(data), data[:1], i)
assert not select.select([u], [], [], 0)[0]
assert c.recv(5, socket.MSG_WAITALL) == b'hello'
print(c.getpeername())""")
            with g.foreground("client") as client:
                cell(client, f"c.sendall({tag!r})")
            # sendall can return with the second short write still in the
            # sender's TCP queue behind an unacknowledged first segment.
            with g.foreground("server") as server:
                self.assertIs(server, peer)
                self.assertEqual(cell(server, "print(c.recv(4, socket.MSG_WAITALL))"), f"{tag!r}\n")
            return answer

        for size in (2, 3):
            with self.subTest(size=size), Cluster(size) as group:
                a = group.add("server", "python", memory=192, cpus=2)
                b = group.add("client", "python", memory=192)
                if size == 3:
                    group.add("other")
                address = "node1" if size == 3 else "peer"
                cell(a, """import socket, select
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.bind(('', 7000))
u.settimeout(2)
s = socket.create_server(('', 7001))
s.settimeout(2)""")
                with a.keep_running():
                    cell(b, f"""import socket
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.connect(('{address}', 7000))
c = socket.create_connection(('{address}', 7001), timeout=2)""")
                cell(a, "c, peer = s.accept(); c.settimeout(2); "
                        "c.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 0)")
                old = a.info()["rx_packets"]
                address_before = cell(a, "print(c.getpeername())")
                cell(b, "for i in range(8): u.send(bytes([i]) * 8000)\nc.sendall(b'hello')")
                self.assertEqual(a.info()["rx_packets"], old)
                point = group.mark()
                self.assertGreaterEqual(point["queued_packets"], 9)
                durable = group.snapshot(new_name())
                self.addCleanup(cleanup, durable)
                self.assertGreaterEqual(durable.info()["queued_packets"], 9)
                with group.template() as template:
                    self.assertGreaterEqual(template.queued_packets, 9)
                    self.assertEqual(template.trained_pages["server"], 0)
                    def exercise(candidate):
                        if size == 3:
                            candidate["other"].checked("exec", cmd="printf trial >file")
                        self.assertEqual(receive(candidate, b"test"), address_before)

                    with template.trained(exercise) as trained:
                        self.assertGreater(min(trained.trained_pages.values()), 0)
                        self.assertEqual(template.trained_pages["server"], 0)
                        with trained.branch() as trial:
                            self.assertEqual(receive(trial, b"warm"), address_before)
                            if size == 3:
                                trial["other"].checked("exec", cmd="test ! -e file")
                    with self.assertRaises(ValueError):
                        template.trained(lambda candidate: False)
                    self.assertEqual(receive(group, b"orig"), address_before)
                    for _ in range(3):
                        group.rewind()
                        self.assertEqual(receive(group, b"back"), address_before)
                    group.unmark()
                    group.close()
                    for i in range(3):
                        with template.branch(workers=i+1) as child:
                            self.assertEqual(receive(child, bytes([i]) * 4), address_before)
                with ClusterSnapshot(durable.name).branch() as child:
                    durable.delete()
                    self.assertEqual(receive(child, b"disk"), address_before)

    def test_interrupted_and_concurrent_publication(self):
        with Cluster(3) as group:
            for idx in ("a", "b", "c"):
                group.add(idx).write("val", idx)
            before = set((ROOT/"state").glob(".cluster-saving-*"))
            dest = ClusterSnapshot(new_name())
            self.addCleanup(cleanup, dest)
            checked = group["b"]._checked_locked

            def fail_stage(op, **opts):
                if op == "stage":
                    raise RuntimeError("middle")
                return checked(op, **opts)

            with patch.object(group["b"], "_checked_locked", side_effect=fail_stage):
                with self.assertRaisesRegex(RuntimeError, "middle"):
                    group.snapshot(dest.name)
            self.assertNotIn(dest, ClusterSnapshot.list())
            with patch("sdk.cluster_store.os.fdatasync", side_effect=OSError("sync")):
                with self.assertRaisesRegex(OSError, "sync"):
                    group.snapshot(dest.name)
            self.assertNotIn(dest, ClusterSnapshot.list())
            self.assertEqual(set((ROOT/"state").glob(".cluster-saving-*")), before)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(group.snapshot, dest.name) for _ in range(2)]
                self.assertEqual(sum(f.exception() is None for f in futures), 1)
                self.assertEqual(sum(isinstance(f.exception(), FileExistsError) for f in futures), 1)
            self.assertIn(dest, ClusterSnapshot.list())
            self.assertEqual(set((ROOT/"state").glob(".cluster-saving-*")), before)
            with self.assertRaises(FileExistsError):
                group.snapshot(dest.name)
        with dest.branch() as branch:
            self.assertEqual([branch[n].read("val") for n in branch.names], ["a", "b", "c"])
        network = dest._path()/"network"
        original = network.read_bytes()
        try:
            network.write_bytes(original[:10])
            with self.assertRaises(ValueError):
                dest.branch()
            network.write_bytes(original[:9] + bytes([original[9] ^ 1]) + original[10:])
            with self.assertRaisesRegex(ValueError, "checksum"):
                dest.branch()
            with self.assertRaises(ValueError):
                ClusterSnapshot("../bad")
        finally:
            network.write_bytes(original)

    def test_cli_clone_and_discard(self):
        def cli(*args):
            return subprocess.check_output([ROOT/"bloodbox", "cluster", *args], text=True)
        first, second = new_name(), new_name()
        for label in (first, second):
            self.addCleanup(cleanup, ClusterSnapshot(label))
        meta = json.loads(cli("create", first, "--node", "api", "alpine", "--node", "user", "ubuntu",
                              "--setup", "api", "printf original >note", "--setup", "user", "printf data >note"))
        self.assertEqual(meta["nodes"], ["api", "user"])
        self.assertIn(meta, json.loads(cli("list")))
        self.assertEqual(meta, json.loads(cli("show", first)))
        self.assertTrue(json.loads(cli("verify", first))["verified"])
        self.assertEqual(cli("run", first, "api", "printf new >note; cat note", "--save", second), "new")
        self.assertEqual(cli("run", first, "api", "cat note"), "original")
        self.assertEqual(cli("run", second, "api", "cat note"), "new")
        self.assertEqual(cli("run", second, "user", "cat note"), "data")
        self.assertEqual(json.loads(cli("delete", second))["deleted"], second)

    @unittest.skipUnless((ROOT/"build/systems/alpine.ext4").exists(), "make systems")
    def test_system_and_agent_disk_and_network(self):
        disk = Volume.import_raw(new_name(), ROOT / "build/systems/alpine.ext4")
        self.addCleanup(cleanup, disk)
        with Cluster() as group:
            server = group.system("os", disk, kernel=None, boot_args="quiet loglevel=4")
            server.expect(b"bb# ", timeout_ms=30000)
            result = server.shell(serve_once(8178, "previous"))
            self.assertTrue(result["ok"], result)
            group.add("client").write("token", "guest")
            point = group.snapshot(new_name())
            self.addCleanup(cleanup, point)
            self.assertTrue(server.shell("echo changed >/root/blob")["ok"])
        disk.delete()
        with point.branch() as group:
            self.assertEqual(group["os"].boot_args, "quiet loglevel=4")
            with group.keep_running("os"):
                out = group["client"].checked("exec", cmd="nc -w 2 peer 8178 </dev/null")
            self.assertEqual(out["stdout"], "previous\n")
            self.assertEqual(group["client"].read("token"), "guest")


if __name__ == "__main__":
    unittest.main()
