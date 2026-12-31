import http.server
import os
from pathlib import Path
import random
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from bloodbox import Box, Snapshot
from sdk import egress

ROOT = Path(__file__).resolve().parents[1]
DIRECT = {"no_proxy": "", "NO_PROXY": ""}


class Policy(unittest.TestCase):
    def test_rules(self):
        rules = egress.Rules(["Example.com", "*.pypi.org", "git.test.org:22", "[2606:4700::1]:443", "private:db.lan:5432"])
        for host, port, expected in (
                ("example.com", 443, True), ("example.com", 80, True), ("example.com", 22, False),
                ("www.example.com", 443, False), ("notexample.com", 443, False),
                ("files.pypi.org", 443, True), ("a.b.pypi.org", 443, True), ("pypi.org", 443, False),
                ("evilpypi.org", 443, False), ("git.test.org", 22, True), ("git.test.org", 443, False),
                ("2606:4700::1", 443, True), ("db.lan", 5432, True), ("db.lan", 443, False)):
            self.assertEqual(rules.permits(host, port), expected, (host, port))
        for bad in ("", "*", "*.com", "*.1.2.3.4", "a b", "host:0", "host:70000", "127.1", "0x7f.1", "http://x.org",
                    "x.org/path", "-x.org", "x..org", "private:x.org", "private:*.x.org:80", "é.org", "a\n.org", 7):
            with self.assertRaises(ValueError, msg=repr(bad)):
                egress.Rules([bad])

    def test_addresses(self):
        for a in ("127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.1", "169.254.169.254", "100.100.1.1", "0.0.0.0",
                  "224.0.0.1", "255.255.255.255", "192.0.2.1", "240.0.0.1", "::1", "::", "fe80::1", "fe80::1%eth0",
                  "fd7a:115c:a1e0::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::7f00:1",
                  "2002:7f00:1::1", "2001:0:1::1", "2001:db8::1"):
            self.assertFalse(egress.public(a), a)
        for a in ("1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8"):
            self.assertTrue(egress.public(a), a)

    def test_requests(self):
        host, port, data, size = egress.parse_request(
            b"POST http://A.example.com./x?y=1 HTTP/1.1\r\nHost: evil.org\r\nContent-Length: 3\r\n"
            b"Proxy-Authorization: secret\r\nConnection: X-Hop\r\nX-Hop: 1\r\nX-Keep: 2")
        self.assertEqual((host, port, size), ("a.example.com", 80, 3))
        self.assertEqual(data, b"POST /x?y=1 HTTP/1.1\r\nHost: a.example.com\r\nX-Keep: 2\r\n"
                               b"Content-Length: 3\r\nConnection: close\r\n\r\n")
        self.assertEqual(egress.parse_request(b"CONNECT [2606:4700::1]:443 HTTP/1.1"),
                         ("2606:4700::1", 443, b"", None))
        for bad in (b"", b"GET / HTTP/1.1", b"GET http://a@b.org/ HTTP/1.1", b"GET  http://b.org/ HTTP/1.1",
                    b"GET https://b.org/ HTTP/1.1", b"GET http://b.org/ HTTP/2", b"CONNECT b.org HTTP/1.1",
                    b"CONNECT a@b.org:443 HTTP/1.1", b"CONNECT b.org:443/x HTTP/1.1",
                    b"GET http://127.1/ HTTP/1.1", b"GET http://0x7f000001/ HTTP/1.1", b"GET http://2130706433/ HTTP/1.1",
                    b"GET http://b.org/ HTTP/1.1\r\nA: 1\r\n folded", b"GET http://b.org/ HTTP/1.1\r\nA : 1",
                    b"GET http://b.org/ HTTP/1.1\r\nA: 1\nHost: c", b"GET http://b.org/ HTTP/1.1\r\nContent-Length: +1",
                    b"GET http://b.org/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2",
                    b"POST http://b.org/ HTTP/1.1\r\nTransfer-Encoding: chunked"):
            with self.assertRaises(egress.Refused, msg=bad):
                egress.parse_request(bad)

    def test_checksum(self):
        def plain(data):
            data += b"\0" * (len(data) & 1)
            total = sum(struct.unpack(f"!{len(data) // 2}H", data))
            while total >> 16:
                total = (total & 0xFFFF) + (total >> 16)
            return total ^ 0xFFFF
        rng = random.Random(3)
        for size in (*range(40), 1460, 8961):
            data = rng.randbytes(size)
            value = egress.checksum(data)
            self.assertEqual(value % 65535, plain(data) % 65535)
            self.assertTrue(egress.ones_valid(data + b"\0" * (size & 1) + struct.pack("!H", value)))

    def test_hostile_frames(self):
        # Mutate valid frames. Nothing may raise, and state must stay bounded.
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with here, there:
            here.setblocking(False)
            there.setblocking(False)

            class Echo:
                def __init__(self, stream):
                    self.stream = stream
                    stream.owner = self

                def advance(self):
                    data = self.stream.read()
                    if self.stream.space() >= len(data):
                        self.stream.send(data)
                    if self.stream.remote_closed:
                        self.stream.finish()

                def lost(self):
                    pass

            stack = egress.Stack(here, Echo)
            rng = random.Random(11)
            ports, seqs = [1000, 1001, 65535], {}
            for i in range(30000):
                port = rng.choice(ports) if rng.random() < .9 else rng.randrange(65536)
                stream = stack.streams.get(port)
                seq = stream.expect if stream and rng.random() < .8 else rng.getrandbits(32)
                ack = stream.next if stream and rng.random() < .8 else rng.getrandbits(32)
                flags = rng.choice([2, 16, 16, 24, 17, 4, rng.randrange(256)])
                options = rng.choice([b"", b"\2\4\x23\0", b"\3\3\7\0", b"\2\1\0\0", rng.randbytes(8)])
                tcp = struct.pack("!HHIIBBHHH", port, egress.PORT, seq, ack, (20 + len(options)) << 2, flags,
                                  rng.choice([0, 1, 512, 65535]), 0, 0) + options + rng.randbytes(rng.choice([0, 0, 1, 900]))
                pseudo = egress.GUEST + egress.PROXY + struct.pack("!HH", 6, len(tcp))
                tcp = tcp[:16] + struct.pack("!H", egress.checksum(pseudo + tcp)) + tcp[18:]
                ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp), i & 0xFFFF, 0x4000, 64, 6, 0, egress.GUEST, egress.PROXY)
                ip = ip[:10] + struct.pack("!H", egress.checksum(ip)) + ip[12:]
                frame = bytearray(egress.PROXY_MAC + b"\2\xbb\0\0\0\x23\x08\0" + ip + tcp)
                if rng.random() < .1:
                    frame[rng.randrange(len(frame))] ^= 1 << rng.randrange(8)
                if rng.random() < .03:
                    del frame[rng.randrange(len(frame)):]
                if rng.random() < .001:
                    frame[12:14] = b"\x88\xb5"
                stack.receive(bytes(frame))
                if i % 50 == 0:
                    for s in list(stack.streams.values()):
                        s.tick(time.monotonic() + rng.choice([0, 100]))
                try:
                    while True:
                        there.recv(16384)
                except BlockingIOError:
                    stack.blocked = False
                self.assertLessEqual(len(stack.streams), egress.CONNECTIONS)
                for s in stack.streams.values():
                    self.assertLessEqual(s.queued, egress.RECEIVE)
                    self.assertLessEqual((s.next - s.base) & 0xFFFFFFFF, len(s.out) + 1)


class Web(http.server.BaseHTTPRequestHandler):
    blob = random.Random(5).randbytes(5 << 20)

    def do_GET(self):
        self.server.seen.append(self.path)
        data = self.blob if self.path == "/big" else b"hello " + self.headers["Host"].encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        import hashlib
        data = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(hashlib.sha256(data).hexdigest().encode())

    def log_message(self, *_):
        pass


class Count(socketserver.BaseRequestHandler):
    """Echo each line with a number that belongs to this connection."""

    def handle(self):
        self.server.live += 1
        try:
            n = 0
            while data := self.request.recv(4096):
                n += 1
                self.request.sendall(b"%d %s" % (n, data))
            self.request.sendall(b"bye\n")
        except OSError:
            pass
        finally:
            self.server.live -= 1


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


FETCH = "import sys,urllib.request as u;sys.stdout.buffer.write(u.urlopen(sys.argv[1]).read())"
TUNNEL = """
import socket
def tunnel(port):
    s = socket.create_connection(("10.77.0.2", 3128), 10)
    s.sendall(f"CONNECT localhost:{port} HTTP/1.1\\r\\n\\r\\n".encode())
    f = s.makefile("rwb", 0)
    status = f.readline()
    while f.readline() not in (b"\\r\\n", b""): pass
    return s, f, status.split()[1]
def ask(f, text):
    f.write(text + b"\\n")
    return f.readline().decode().strip()
"""


@unittest.skipUnless(sys.platform == "linux" and (ROOT / "build/python.sqfs").is_file(), "requires the Python image")
@unittest.skipUnless((ROOT / "build/vmlinux-link").exists(), "run make link")
class Network(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web, cls.count = Server(("127.0.0.1", 0), Web), Server(("127.0.0.1", 0), Count)
        cls.web.seen, cls.count.live = [], 0
        for server in (cls.web, cls.count):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)
        cls.port, cls.other = (s.server_address[1] for s in (cls.web, cls.count))
        cls.allow = [f"private:localhost:{cls.port}", f"private:localhost:{cls.other}"]

    def fetch(self, vm, url, **options):
        return vm.exec(argv=["python3", "-c", FETCH, url], env=DIRECT, timeout_ms=20000, **options)

    def settle(self, live):
        end = time.monotonic() + 5
        while self.count.live != live and time.monotonic() < end:
            time.sleep(.01)
        self.assertEqual(self.count.live, live)

    def test_allow_deny_and_log(self):
        import hashlib
        with Box("python", memory=128, allow_hosts=self.allow) as vm:
            url = f"http://localhost:{self.port}"
            r = self.fetch(vm, url + "/secret-path")
            self.assertEqual(r["stdout"], f"hello localhost:{self.port}", r)
            for bad in ("http://example.com/", f"http://127.0.0.1:{self.port}/", "http://localhost:1/", "https://example.com/"):
                self.assertIn("403", self.fetch(vm, bad)["stderr"], bad)
            code = (f"import hashlib,urllib.request as u;d=u.urlopen('{url}/big').read();"
                    f"print(hashlib.sha256(d).hexdigest());print(u.urlopen('{url}/',data=d).read().decode())")
            r = vm.exec(argv=["python3", "-c", code], env=DIRECT, timeout_ms=30000)
            digest = hashlib.sha256(Web.blob).hexdigest()
            self.assertEqual(r["stdout"].split(), [digest] * 2, r)
            # There is no other way out: no other port, address or protocol.
            code = """
import socket
for family, kind, target in ((2,1,("10.77.0.2",80)),(2,1,("1.1.1.1",443)),(2,2,("1.1.1.1",53)),(2,1,("169.254.169.254",80))):
    s = socket.socket(family, kind); s.settimeout(.3)
    try: s.connect(target); s.send(b"x"); s.recv(1); print("reached", target)
    except OSError: pass
try: socket.getaddrinfo("example.com", 80); print("resolved")
except OSError: pass
"""
            r = vm.exec(argv=["python3", "-c", code], timeout_ms=20000)
            self.assertEqual((r["code"], r["stdout"]), (0, ""), r)
            log = vm.network_log()
            self.assertEqual([e["action"] for e in log[:6]], ["allow", "close", "deny", "deny", "deny", "deny"])
            self.assertEqual({e["host"] for e in log}, {"localhost", "example.com", "127.0.0.1"})
            self.assertNotIn("secret-path", str(log))
        self.assertGreaterEqual(len(vm.network_log()), len(log))

    def test_offline_by_default(self):
        with Box("python") as vm:
            r = vm.exec("env | grep -ci proxy; ls /sys/class/net")
            self.assertEqual(r["stdout"].split(), ["0", "lo"])
            with self.assertRaises(ValueError):
                vm.network_log()
        for options in (dict(allow_hosts=[]), dict(allow_hosts="example.com"), dict(allow_hosts=["*"]),
                        dict(allow_hosts=["a.org"], docker=True)):
            with self.assertRaises(ValueError):
                Box("docker" if options.get("docker") else "alpine", **options)

    def test_private_names_are_refused(self):
        # localhost is on the list, but only as a public name.
        with Box("python", memory=128, allow_hosts=[f"localhost:{self.port}"]) as vm:
            before = len(self.web.seen)
            r = self.fetch(vm, f"http://localhost:{self.port}/")
            self.assertIn("403", r["stderr"])
            self.assertEqual(vm.network_log()[-1]["reason"], "localhost: the name has no public address")
            self.assertEqual(len(self.web.seen), before)

    def test_tunnel_and_half_close(self):
        with Box("python", memory=128, allow_hosts=self.allow) as vm:
            code = TUNNEL + f"""
all = [tunnel({self.other}) for _ in range(40)]
print({{c for _, _, c in all}}, [ask(f, b"x") for _, f, _ in all].count("1 x"))
s, f, _ = all[0]
s.shutdown(socket.SHUT_WR)
print(f.readline(), f.readline())
"""
            r = vm.exec(argv=["python3", "-c", code], timeout_ms=20000)
            self.assertEqual(r["stdout"], "{b'200'} 40\nb'bye\\n' b''\n", r)
            self.settle(0)

    def test_every_rewind_cuts_connections(self):
        with Box("python", memory=128, allow_hosts=self.allow) as vm:
            state = lambda source: vm.checked("python", source=source, timeout_ms=10000)["stdout"].strip()
            state(TUNNEL)
            state(f"s, f, status = tunnel({self.other})")
            self.assertEqual(state("print(ask(f, b'a'))"), "1 a")
            retry = """
try: print(repr(ask(f, b'late')))
except OSError as e: print(type(e).__name__)
"""
            for undo in ("mark", "savepoint", "trial"):
                with self.subTest(undo):
                    self.settle(1)  # the rollback point includes a live connection
                    if undo == "mark":
                        vm.mark()
                        self.assertTrue(state("print(ask(f, b'b'))").endswith(" b"))
                        vm.rewind()
                        vm.unmark()
                    elif undo == "savepoint":
                        point = vm.checked("savepoint")["ticket"]
                        self.assertTrue(state("print(ask(f, b'b'))").endswith(" b"))
                        vm.checked("rollback", ticket=point)
                    else:
                        r = vm.checked("trial", language="python", source="print(ask(f, b'b'))")
                        self.assertTrue(r["stdout"].strip().endswith(" b"), r)
                    # The remote end saw messages the guest no longer knows of.
                    self.settle(0)
                    self.assertIn(state(retry), ("ConnectionResetError", "BrokenPipeError", "''"))
                    self.assertEqual(state(f"s, f, status = tunnel({self.other})\nprint(ask(f, b'new'))"), "1 new")

    def test_branches_have_separate_access(self):
        with Box("python", memory=128, allow_hosts=self.allow) as vm:
            url = f"http://localhost:{self.port}/"
            state = lambda box, source: box.checked("python", source=source, timeout_ms=10000)["stdout"].strip()
            state(vm, TUNNEL + f"s, f, status = tunnel({self.other})\n")
            with vm.fork() as child:
                self.assertEqual(self.fetch(child, url)["code"], 0)
                self.assertEqual(state(child, "try: print(repr(ask(f, b'x')))\nexcept OSError: print('cut')"), "cut")
                self.assertEqual({e["port"] for e in child.network_log()}, {self.port})
                self.assertEqual({e["port"] for e in vm.network_log()}, {self.other})
            self.assertEqual(state(vm, "print(ask(f, b'still here'))"), "1 still here")
            name = f"egress-{os.getpid()}"
            vm.snapshot(name)
            try:
                saved = next(s for s in Snapshot.list("python") if s.name == name)
                self.assertEqual(saved.link_side, egress.SIDE)
                with saved.branch() as offline:
                    self.assertNotEqual(self.fetch(offline, url, )["code"], 0)
                with saved.branch(allow_hosts=self.allow[:1]) as online:
                    self.assertEqual(self.fetch(online, url)["code"], 0)
                    self.assertIn("403", self.fetch(online, f"http://localhost:{self.other}/")["stderr"])
            finally:
                vm.delete(name)
            with vm.template() as seed, seed.sessions(1) as pool:
                for _ in range(2):
                    with pool.acquire() as box:
                        self.assertEqual(self.fetch(box, url)["code"], 0)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "net.log"
            command = [ROOT / "bloodbox", "run", "--memory", "128", "--env", "no_proxy=", "--allow", self.allow[0], "--network-log", log,
                       "python", "--", "python3", "-c", FETCH]
            r = subprocess.run([*command, f"http://localhost:{self.port}/"], capture_output=True, timeout=30)
            self.assertEqual((r.returncode, r.stdout), (0, f"hello localhost:{self.port}".encode()), r.stderr)
            self.assertIn('"allow"', log.read_text())
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        r = subprocess.run([ROOT / "bloodbox", "run", "--allow", "*", "python", "true"], capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 2, r)
        self.assertIn(b"allowlist", r.stderr)

    def test_proxy_ends_with_the_vm(self):
        def brokers(pid):
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            return [int(c) for c in children]
        for end in ("close", "kill"):
            vm = Box("python", memory=128, allow_hosts=self.allow)
            vm.checked("exec", cmd="true")
            self.assertEqual(brokers(vm.process.pid), [])
            pids = [vm._proxy.pid]
            fds = os.listdir(f"/proc/{pids[0]}/fd")
            self.assertLessEqual(len(fds), 10)  # nothing inherited from the controller
            vm.process.kill() if end == "kill" else None
            vm.close() if end == "close" else vm.process.wait()
            deadline = time.monotonic() + 3
            def alive(pid):
                try:
                    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
                except OSError:
                    return False
            while alive(pids[0]) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(alive(pids[0]))
            if end == "kill":
                try:
                    vm.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
