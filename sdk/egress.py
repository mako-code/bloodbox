"""Opt-in, allowlisted HTTP(S) access for one VM.

This program sits between a VMM and the network. The VMM keeps no network
rights at all. It owns one end of an unnamed Unix datagram pair and passes
Ethernet frames. The process at the other end speaks just enough ARP and TCP
to accept connections to one proxy port, checks each destination against the
operator's list, and opens the outgoing connection itself.

    python3 -I sdk/egress.py --allow example.com [--log FILE] -- COMMAND...

runs COMMAND with BLOODBOX_LINK_FD set, and ends with it. Guest traffic is
untrusted input. There is no forwarding, no DNS service and no raw TCP.
"""
from collections import deque
import errno
import ipaddress
import json
import os
import re
import selectors
import signal
import socket
import struct
import sys
import time

GUEST = bytes([10, 77, 0, 1])
PROXY = bytes([10, 77, 0, 2])
PROXY_MAC = bytes([2, 0xBB, 0, 0, 0, 2])
PORT = 3128
RESET_TYPE = 0x88B5  # local experimental EtherType, sent by the VMM after a rewind

MSS = 8960
WINDOW_SHIFT = 5
RECEIVE = 512 * 1024
SEND = 512 * 1024
HEAD_LIMIT = 64 * 1024
CONNECTIONS = 128
RETRY = 0.4
CONNECT_TIMEOUT = 15
LOG_LIMIT = 16 << 20

FIN, SYN, RST, PSH, ACK = 1, 2, 4, 8, 16
_LABEL = r"(?!-)[a-z0-9_-]{1,63}(?<!-)"
_HOST = re.compile(rf"{_LABEL}(\.{_LABEL})*")
_TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


# ---------------------------------------------------------------- policy

def host_name(text):
    """Normalize a DNS name or address literal. None if it is neither."""
    name = text.lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        pass
    if len(name) > 253 or not _HOST.fullmatch(name):
        return None
    # Resolvers accept short, octal and hexadecimal IPv4 spellings such as
    # 127.1 or 0x7f000001. No public name ends in a numeric label.
    if re.fullmatch(r"\d+|0x[0-9a-f]*", name.rsplit(".", 1)[-1]):
        return None
    return name


class Rules:
    """`host`, `*.host`, `host:port` or `*.host:port`. Default ports are 80 and 443.

    Names may only lead to public addresses. `private:host:port` names one
    service on this machine or its networks which the guest may reach.
    """

    def __init__(self, entries):
        self.exact, self.suffix, self.private = {}, {}, set()
        for entry in entries:
            if not isinstance(entry, str):
                raise ValueError("allowlist entries must be strings")
            text, ports = entry.strip(), {80, 443}
            private = re.fullmatch(r"private:(.+:\d{1,5})", text)
            if private:
                text = private[1]
            match = re.fullmatch(r"(\[[^\]]+\]|[^:]+):(\d{1,5})", text)
            if match:
                text, ports = match[1], {int(match[2])}
            table = self.exact
            if text.startswith("*."):
                table, text = self.suffix, text[2:]
            name = host_name(text)
            if name is None or not all(1 <= p <= 65535 for p in ports):
                raise ValueError(f"invalid allowlist entry {entry!r}")
            if table is self.suffix and ("." not in name or _address(name)):
                raise ValueError(f"wildcard {entry!r} is too broad")
            if private:
                if table is self.suffix:
                    raise ValueError(f"private entry {entry!r} must name one host")
                self.private.add((name, *ports))
            else:
                table.setdefault(name, set()).update(ports)

    def permits(self, host, port):
        if (host, port) in self.private or port in self.exact.get(host, ()):
            return True
        parts = host.split(".")
        return any(port in self.suffix.get(".".join(parts[i:]), ()) for i in range(1, len(parts)))


def _address(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


_EMBEDDED = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")]


def public(address):
    """True only for a global unicast address which does not embed another one."""
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in n for n in _EMBEDDED):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or
                                 ip.is_loopback or ip.is_link_local or ip.is_private)


def own(family, sockaddr):
    """The host's own public addresses can expose services meant for local use."""
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(sockaddr)
        except OSError:
            return False  # unroutable, the real connection reports it
        return probe.getsockname()[0] == sockaddr[0]


def resolve(host, port, private=False):
    """Return usable addresses. The caller connects to these, never to the name again."""
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    usable = []
    for family, _, _, _, sockaddr in found:
        if (family in (socket.AF_INET, socket.AF_INET6) and
                (private or (public(sockaddr[0]) and not own(family, sockaddr)))):
            if (family, sockaddr) not in usable:
                usable.append((family, sockaddr))
    if not usable:
        raise PermissionError("the name has no public address")
    return usable[:4]


class Refused(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def parse_request(head):
    """Return host, port, the bytes to forward and the exact body size (None for a tunnel)."""
    lines = head.split(b"\r\n")
    parts = lines[0].split(b" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]) or parts[2] not in (b"HTTP/1.1", b"HTTP/1.0"):
        raise Refused(400, "malformed request line")
    method, target, version = parts
    if any(c < 33 or c > 126 for c in target):
        raise Refused(400, "malformed request target")
    headers = []
    for line in lines[1:]:
        name, colon, value = line.partition(b":")
        # Obsolete line folding and bare CR or LF can hide a second header.
        if not colon or not _TOKEN.fullmatch(name) or any(c in value for c in b"\r\n\0"):
            raise Refused(400, "malformed header")
        headers.append((name, value.strip(b" \t")))
    text = target.decode("ascii")
    if method == b"CONNECT":
        match = re.fullmatch(r"(\[[0-9A-Fa-f:.]+\]|[^:/@?#\[\]]+):(\d{1,5})", text)
        host = host_name(match[1]) if match else None
        port = int(match[2]) if match else 0
        if host is None or not 1 <= port <= 65535:
            raise Refused(400, "malformed CONNECT target")
        return host, port, b"", None
    match = re.fullmatch(r"http://(\[[0-9A-Fa-f:.]+\]|[^:/@?#\[\]]+)(?::(\d{1,5}))?([/?][^#]*)?", text, re.I)
    host = host_name(match[1]) if match else None
    if host is None:
        raise Refused(400, "use an absolute http:// URL or CONNECT")
    port = int(match[2] or 80)
    if not 1 <= port <= 65535:
        raise Refused(400, "invalid port")
    path = match[3] or "/"
    if path[0] == "?":
        path = "/" + path
    drop = {b"host", b"connection", b"keep-alive", b"te", b"trailer", b"upgrade", b"content-length", b"expect"}
    lengths = set()
    for name, value in headers:
        lower = name.lower()
        if lower == b"connection":
            drop.update(v.strip().lower() for v in value.split(b","))
        elif lower == b"transfer-encoding":
            raise Refused(411, "send a Content-Length")
        elif lower == b"content-length":
            lengths.add(value)
    if len(lengths) > 1 or any(not re.fullmatch(rb"\d{1,15}", v) for v in lengths):
        raise Refused(400, "malformed Content-Length")
    size = int(lengths.pop()) if lengths else 0
    name = f"[{host}]" if ":" in host else host
    out = [method + b" " + path.encode() + b" " + version,
           b"Host: " + (name if port == 80 else f"{name}:{port}").encode()]
    out += [n + b": " + v for n, v in headers
            if n.lower() not in drop and not n.lower().startswith(b"proxy-")]
    if size or method in (b"POST", b"PUT", b"PATCH"):
        out.append(b"Content-Length: " + str(size).encode())
    # A second request on this connection could name another virtual host.
    out.append(b"Connection: close")
    return host, port, b"\r\n".join(out) + b"\r\n\r\n", size


# ---------------------------------------------------------------- packets

def checksum(data):
    """Ones' complement sum. Folding a big integer is far faster than a loop."""
    if len(data) & 1:
        data += b"\0"
    total = int.from_bytes(data, "big") % 65535
    # Zero and 0xffff are the same value. Only an all-zero input sums to 0.
    return 65535 - (total or 65535)


def ones_valid(data):
    if len(data) & 1:
        data += b"\0"
    return int.from_bytes(data, "big") % 65535 == 0


def after(a, b):
    """a > b in 32-bit sequence space."""
    return 0 < (a - b) & 0xFFFFFFFF < 0x80000000


class Stream:
    """The proxy's side of one guest TCP connection, over a reliable, ordered link."""

    def __init__(self, stack, port, mac, seq, options, window):
        self.stack, self.port, self.mac = stack, port, mac
        self.expect = (seq + 1) & 0xFFFFFFFF
        self.base = self.next = int.from_bytes(os.urandom(4), "big")
        self.top = self.base       # one past the highest number ever sent
        self.out = bytearray()     # unacknowledged and unsent bytes from base
        self.inbox = deque()
        self.queued = 0
        self.advertised = 0
        self.mss, self.shift = 1460 if options.get(2) is None else options[2], options.get(3)
        self.window = window       # never scaled in a SYN
        self.established = self.fin = self.fin_acked = False
        self.fin_seq = None
        self.remote_closed = self.dead = False
        self.timer = time.monotonic() + RETRY
        self.retries = 0
        self.owner = None
        self.syn()

    def syn(self):
        options = struct.pack("!BBH", 2, 4, MSS)
        if self.shift is not None:
            options += struct.pack("!BBBB", 1, 3, 3, WINDOW_SHIFT)
        self.stack.segment(self, self.base, SYN | ACK, options=options, window=65535)
        self.next = self.top = (self.base + 1) & 0xFFFFFFFF
        self.advertised = 65535

    def room(self):
        return max(0, RECEIVE - self.queued)

    def acknowledge(self):
        self.stack.segment(self, self.next, ACK)

    def handle(self, seq, ack, flags, window, data):
        if flags & RST:
            # Only an exact in-window reset is accepted.
            if seq == self.expect:
                self.close()
            return
        if flags & SYN:
            if not self.established:
                self.syn()
            else:
                self.acknowledge()
            return
        if not flags & ACK or after(ack, self.top):
            return self.acknowledge() if self.established else None
        if not self.established:
            if ack != self.top:
                return None
            self.base = ack
            self.established = True
        self.window = window << (self.shift or 0)
        acked = (ack - self.base) & 0xFFFFFFFF
        if after(ack, self.base) and not self.fin_acked:
            if after(ack, self.next):
                self.next = ack    # the original arrived before its repetition
            if self.fin_seq is not None and after(ack, self.fin_seq):
                self.fin_acked = True
                acked -= 1
            del self.out[:acked]
            self.base = ack
            self.retries = 0
            self.timer = time.monotonic() + RETRY
        fresh = False
        if data or flags & FIN:
            offset = (self.expect - seq) & 0xFFFFFFFF
            if offset <= len(data) and not self.remote_closed:
                new = data[offset:]
                if len(new) <= self.room():
                    if new:
                        self.inbox.append(new)
                        self.queued += len(new)
                        self.expect = (self.expect + len(new)) & 0xFFFFFFFF
                        fresh = True
                    if flags & FIN:
                        self.expect = (self.expect + 1) & 0xFFFFFFFF
                        self.remote_closed = fresh = True
            self.acknowledge()
        self.push()
        if self.fin_acked and self.remote_closed:
            self.close()
        elif self.owner is not None and (fresh or acked):
            self.owner.advance()
        return None

    def read(self):
        """Take all received bytes and reopen the window if it was nearly closed."""
        data = b"".join(self.inbox)
        self.inbox.clear()
        self.queued = 0
        if data and self.advertised < RECEIVE // 2 and not self.dead:
            self.acknowledge()
        return data

    def space(self):
        return max(0, SEND - len(self.out))

    def send(self, data):
        self.out += data
        self.push()

    def finish(self):
        self.fin = True
        self.push()

    def advance(self, n):
        self.next = (self.next + n) & 0xFFFFFFFF
        if after(self.next, self.top):
            self.top = self.next

    def waiting(self):
        """Something was sent, or could not be, and the guest has yet to confirm it."""
        return not self.established or bool(self.out) or (self.fin and not self.fin_acked)

    def push(self):
        while self.established and not self.dead and not self.fin_acked:
            sent = (self.next - self.base) & 0xFFFFFFFF
            if sent > len(self.out):
                return             # nothing follows the FIN
            n = min(len(self.out) - sent, self.window - sent, self.mss, MSS)
            if n > 0:
                if not self.stack.segment(self, self.next, ACK | PSH, bytes(self.out[sent:sent + n])):
                    return
                if not sent:
                    self.timer = time.monotonic() + RETRY
                self.advance(n)
            elif self.fin and sent == len(self.out):
                if self.stack.segment(self, self.next, ACK | FIN):
                    self.fin_seq = self.next
                    self.advance(1)
                return
            else:
                return

    def tick(self, now):
        """The link loses nothing. A resend covers a full queue or a closed window."""
        if self.dead or now < self.timer:
            return
        self.timer = now + min(RETRY * 2 ** min(self.retries, 6), 30)
        if not self.waiting():
            return
        # A guest does not run between tool calls. Never give up on it.
        self.retries += 1
        if not self.established:
            return self.syn()
        if self.window == 0 and self.out:
            if self.stack.segment(self, self.base, ACK | PSH, bytes(self.out[:1])) and self.next == self.base:
                self.advance(1)
            return None
        self.next = self.base
        return self.push()

    def close(self):
        if not self.dead:
            self.dead = True
            self.stack.forget(self)
            if self.owner is not None:
                self.owner.lost()

    def abort(self):
        if not self.dead:
            self.stack.segment(self, self.next, RST | ACK)
            self.close()


class Stack:
    def __init__(self, link, accept):
        self.link, self.accept = link, accept
        self.streams = {}
        self.packet = 0
        self.blocked = False       # wait until the link is writable

    def transmit(self, frame):
        if self.blocked:
            return False
        try:
            self.link.send(frame)
            return True
        except (BlockingIOError, InterruptedError):
            self.blocked = True
            return False
        except OSError as error:
            if error.errno == errno.ENOBUFS:
                self.blocked = True
                return False
            raise

    def segment(self, stream, seq, flags, data=b"", options=b"", window=None):
        if window is None:
            stream.advertised = room = stream.room()
            window = min(65535, room >> WINDOW_SHIFT if stream.shift is not None else room)
        return self.raw(stream.mac, PORT, stream.port, seq, stream.expect, flags, window, data, options)

    def raw(self, mac, source, port, seq, ack, flags, window, data=b"", options=b""):
        size = 20 + len(options)
        tcp = struct.pack("!HHIIBBHHH", source, port, seq, ack, size << 2, flags, window, 0, 0) + options + data
        pseudo = PROXY + GUEST + struct.pack("!HH", 6, len(tcp))
        tcp = tcp[:16] + struct.pack("!H", checksum(pseudo + tcp)) + tcp[18:]
        self.packet = self.packet + 1 & 0xFFFF
        ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp), self.packet, 0x4000, 64, 6, 0, PROXY, GUEST)
        ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
        return self.transmit(mac + PROXY_MAC + b"\x08\0" + ip + tcp)

    def receive(self, frame):
        if len(frame) < 14:
            return
        kind = frame[12] << 8 | frame[13]
        if kind == RESET_TYPE:
            for stream in list(self.streams.values()):
                stream.abort()  # the guest is at an earlier point of this conversation
        elif kind == 0x0806:
            self.arp(frame)
        elif kind == 0x0800:
            self.ip(frame)

    def arp(self, frame):
        body = frame[14:42]
        if len(body) == 28 and body[:8] == b"\0\1\x08\0\6\4\0\1" and body[14:18] == GUEST and body[24:28] == PROXY:
            mac = body[8:14]
            self.transmit(mac + PROXY_MAC + b"\x08\x06\0\1\x08\0\6\4\0\2" + PROXY_MAC + PROXY + mac + GUEST)

    def ip(self, frame):
        packet = frame[14:]
        if len(packet) < 40 or packet[0] != 0x45:
            return
        total = packet[2] << 8 | packet[3]
        if (not 40 <= total <= len(packet) or (packet[6] << 8 | packet[7]) & 0x3FFF or packet[9] != 6 or
                packet[12:16] != GUEST or packet[16:20] != PROXY or not ones_valid(packet[:20])):
            return
        tcp = packet[20:total]
        source, target, seq, ack, offset, flags, window, _, _ = struct.unpack("!HHIIBBHHH", tcp[:20])
        size = (offset >> 4) * 4
        if (size < 20 or size > len(tcp) or
                not ones_valid(PROXY + GUEST + struct.pack("!HH", 6, len(tcp)) + tcp)):
            return
        mac, data = frame[6:12], tcp[size:]
        stream = self.streams.get(source) if target == PORT else None
        if flags & (SYN | ACK | RST) == SYN and target == PORT:
            if stream is not None and (stream.established or stream.expect != (seq + 1) & 0xFFFFFFFF):
                stream.close()  # the port has been reused by a restored guest
                stream = None
            if stream is None and len(self.streams) < CONNECTIONS:
                stream = Stream(self, source, mac, seq, tcp_options(tcp[20:size]), window)
                self.streams[source] = stream
                self.accept(stream)
                return
        if stream is not None:
            stream.handle(seq, ack, flags, window, data)
        elif not flags & RST:
            # An unknown connection, usually one from before a rewind.
            answer = (seq + len(data) + bool(flags & (SYN | FIN))) & 0xFFFFFFFF
            if flags & ACK:
                self.raw(mac, target, source, ack, answer, RST, 0)
            else:
                self.raw(mac, target, source, 0, answer, RST | ACK, 0)

    def forget(self, stream):
        if self.streams.get(stream.port) is stream:
            del self.streams[stream.port]


def tcp_options(data):
    found, at = {}, 0
    while at < len(data) and data[at]:
        if data[at] == 1:
            at += 1
            continue
        if at + 1 >= len(data) or not 2 <= data[at + 1] <= len(data) - at:
            break
        kind, value = data[at], data[at + 2:at + data[at + 1]]
        if kind == 2 and len(value) == 2:
            found[2] = max(536, int.from_bytes(value, "big"))
        elif kind == 3 and len(value) == 1:
            found[3] = min(value[0], 14)
        at += data[at + 1]
    return found


# ---------------------------------------------------------------- proxy

class Relay:
    """One proxied request or tunnel."""

    def __init__(self, broker, stream):
        self.broker, self.stream = broker, stream
        self.head = b""
        self.state = "head"
        self.host = self.port = self.ip = None
        self.method = "HTTP"
        self.left = 0              # request bytes still permitted, None for a tunnel
        self.up = bytearray()
        self.sock = None
        self.events = 0
        self.targets = []
        self.sent = self.received = 0
        self.shut = False          # request side finished
        self.reply = b""
        self.started = time.monotonic()
        self.deadline = None
        stream.owner = self

    def advance(self):
        if self.state == "head":
            self.head += self.stream.read()
            end = self.head.find(b"\r\n\r\n")
            if end < 0:
                if len(self.head) > HEAD_LIMIT:
                    self.refuse(431, "request header too large")
                elif self.stream.remote_closed:
                    self.stream.abort()
                return
            head, rest = self.head[:end], self.head[end + 4:]
            self.head = b""
            try:
                if end > HEAD_LIMIT:
                    raise Refused(431, "request header too large")
                self.host, self.port, forward, self.left = parse_request(head)
                self.method = "CONNECT" if self.left is None else "HTTP"
                if not self.broker.rules.permits(self.host, self.port):
                    raise Refused(403, f"{self.host}:{self.port} is not on the allowlist")
            except Refused as error:
                self.refuse(error.status, str(error))
                return
            self.up += forward
            self.take(rest)
            self.state = "resolve"
            self.broker.lookup(self)
        elif self.state in ("resolve", "connect", "open"):
            if len(self.up) < RECEIVE:
                self.take(self.stream.read())
            if self.state == "open":
                self.write()
                self.interest()
        else:
            self.stream.read()  # answered already

    def take(self, data):
        if self.left is not None:
            data = data[:self.left]  # later bytes would be another request
            self.left -= len(data)
        self.up += data

    def refuse(self, status, reason):
        self.log("deny" if status == 403 else "error", reason)
        self.answer(status, reason)

    def answer(self, status, reason):
        self.state = "done"
        body = f"bloodbox: {reason}\n".encode()
        name = {400: "Bad Request", 403: "Forbidden", 411: "Length Required",
                431: "Request Header Fields Too Large", 502: "Bad Gateway", 504: "Gateway Timeout"}[status]
        self.stream.send(f"HTTP/1.1 {status} {name}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}"
                         "\r\nConnection: close\r\n\r\n".encode() + body)
        self.stream.finish()

    def resolved(self, targets, error):
        if self.stream.dead:
            return
        if error is not None:
            if isinstance(error, PermissionError):
                self.refuse(403, f"{self.host}: {error}")
            else:
                self.refuse(502, f"cannot resolve {self.host}")
            return
        self.targets = targets
        self.state = "connect"
        self.connect("no address")

    def connect(self, reason):
        while self.targets:
            family, address = self.targets.pop(0)
            self.ip = address[0]
            sock = socket.socket(family, socket.SOCK_STREAM | socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC)
            code = sock.connect_ex(address)
            if code in (0, errno.EINPROGRESS):
                self.sock = sock
                self.deadline = time.monotonic() + CONNECT_TIMEOUT
                self.broker.watch(self, selectors.EVENT_WRITE)
                return
            sock.close()
            reason = os.strerror(code)
        self.refuse(502, f"cannot connect to {self.host}: {reason}")

    def drop_socket(self):
        if self.sock is not None:
            self.broker.watch(self, 0)
            self.sock.close()
            self.sock = None
        self.deadline = None

    def ready(self, events):
        if self.state == "connect":
            code = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if code:
                self.drop_socket()
                self.connect(os.strerror(code))
                return
            self.state, self.deadline = "open", None
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.log("allow")
            if self.left is None:
                self.stream.send(b"HTTP/1.1 200 Connection established\r\n\r\n")
        if events & selectors.EVENT_READ and self.stream.space():
            try:
                data = self.sock.recv(min(262144, self.stream.space()))
            except (BlockingIOError, InterruptedError):
                data = None
            except OSError:
                self.finish("upstream reset")
                self.stream.abort()
                return
            if data:
                self.received += len(data)
                self.stream.send(data)
            elif data == b"":
                self.finish()
                self.stream.finish()
                return
        self.write()
        self.interest()

    def write(self):
        if self.sock is None:
            return
        while self.up:
            try:
                n = self.sock.send(memoryview(self.up)[:262144])
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self.up.clear()
                self.shut = True
                return
            del self.up[:n]
            self.sent += n
        if self.stream.queued:
            self.take(self.stream.read())
            if self.up:
                return self.write()
        # Some servers treat an early half-close as an abort. Only pass on
        # the guest's own, and only for a tunnel.
        if self.left is None and self.stream.remote_closed and not self.shut:
            self.shut = True
            try:
                self.sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def interest(self):
        if self.sock is None or self.state != "open":
            return
        self.broker.watch(self, (selectors.EVENT_READ if self.stream.space() else 0) |
                          (selectors.EVENT_WRITE if self.up else 0))

    def finish(self, reason=None):
        if self.state == "open":
            self.log("close", reason)
        self.state = "done"
        self.drop_socket()

    def lost(self):
        self.finish("guest closed")
        self.broker.relays.discard(self)

    def expire(self, now):
        if self.deadline is not None and now > self.deadline:
            self.drop_socket()
            self.connect("timed out")

    def log(self, action, reason=None):
        entry = dict(time=round(time.time(), 3), action=action, method=self.method, host=self.host, port=self.port)
        if self.ip:
            entry["address"] = self.ip
        if action == "close":
            entry.update(sent=self.sent, received=self.received,
                         ms=round((time.monotonic() - self.started) * 1000))
        if reason:
            entry["reason"] = reason
        self.broker.log(entry)


class Broker:
    def __init__(self, link, rules, log, parent):
        # Imported here because the VMM waits for the launcher, not for us.
        from concurrent.futures import ThreadPoolExecutor
        self.rules, self.output, self.logged = rules, log, 0
        link.setblocking(False)
        self.link = link
        self.selector = selectors.DefaultSelector()
        self.stack = Stack(link, self.accept)
        self.relays = set()
        self.pool = ThreadPoolExecutor(4, thread_name_prefix="resolve")
        self.done = deque()
        self.wake, self.bell = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.selector.register(link, selectors.EVENT_READ, "link")
        self.selector.register(self.wake, selectors.EVENT_READ, "wake")
        self.selector.register(parent, selectors.EVENT_READ, "parent")

    def accept(self, stream):
        self.relays.add(Relay(self, stream))

    def watch(self, relay, events):
        """A selector cannot hold a socket without events, so detach a stalled one."""
        if events != relay.events:
            if not events:
                self.selector.unregister(relay.sock)
            elif relay.events:
                self.selector.modify(relay.sock, events, relay)
            else:
                self.selector.register(relay.sock, events, relay)
            relay.events = events

    def lookup(self, relay):
        def work(host, port):
            try:
                result = resolve(host, port, (host, port) in self.rules.private), None
            except (OSError, UnicodeError) as error:
                result = None, error
            self.done.append((relay, *result))
            try:
                os.write(self.bell, b"x")
            except BlockingIOError:
                pass
        self.pool.submit(work, relay.host, relay.port)

    def log(self, entry):
        if self.output is None or self.logged >= LOG_LIMIT:
            return
        line = json.dumps(entry).encode() + b"\n"
        self.logged += len(line)
        if self.logged >= LOG_LIMIT:
            line += b'{"action": "log full"}\n'
        try:
            os.write(self.output, line)
        except OSError:
            self.logged = LOG_LIMIT

    def run(self):
        writable = False
        while True:
            if self.stack.blocked != writable:
                writable = self.stack.blocked
                self.selector.modify(self.link, selectors.EVENT_READ |
                                     (selectors.EVENT_WRITE if writable else 0), "link")
            streams = self.stack.streams
            timers = (any(s.waiting() for s in streams.values()) or
                      any(r.deadline is not None for r in self.relays))
            for key, events in self.selector.select(RETRY / 2 if timers else None):
                if key.data == "parent":
                    return
                if key.data == "wake":
                    os.read(self.wake, 4096)
                    while self.done:
                        relay, targets, error = self.done.popleft()
                        relay.resolved(targets, error)
                elif key.data == "link":
                    if events & selectors.EVENT_WRITE:
                        self.stack.blocked = False
                    self.drain()
                    if events & selectors.EVENT_WRITE:
                        for stream in list(streams.values()):
                            stream.push()
                elif key.data.sock is key.fileobj:
                    key.data.ready(events)
            if timers:
                now = time.monotonic()
                for stream in list(streams.values()):
                    stream.tick(now)
                for relay in list(self.relays):
                    relay.expire(now)

    def drain(self):
        for _ in range(256):
            try:
                frame = self.link.recv(16384)
            except (BlockingIOError, InterruptedError):
                return
            self.stack.receive(frame)


def serve(link, rules, log, parent):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        Broker(link, rules, log, parent).run()
    except ConnectionError:
        pass
    finally:
        os._exit(0)


SIDE = 35  # BB_EGRESS in host/native/link.h


def _pair():
    pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    for end in pair:
        for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            end.setsockopt(socket.SOL_SOCKET, option, 1 << 20)
    return pair


def attach(entries, log_fd, link, pid):
    """Serve the other end of a new VMM's link. Used by the SDK to start both in parallel."""
    import subprocess
    parent = os.pidfd_open(pid)
    try:
        allow = [arg for entry in entries for arg in ("--allow", entry)]
        return subprocess.Popen(
            [sys.executable, "-I", "-S", os.path.abspath(__file__), *allow, "--log-fd", str(log_fd),
             "--link-fd", str(link), "--parent-fd", str(parent)],
            pass_fds=(log_fd, link, parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            env={}, close_fds=True)
    finally:
        os.close(parent)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--allow", action="append", default=[], metavar="HOST[:PORT]")
    parser.add_argument("--log", help="append one JSON record per decision")
    for name in ("--log-fd", "--link-fd", "--parent-fd"):
        parser.add_argument(name, type=int, help=argparse.SUPPRESS)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not args.allow or (not command) == (args.link_fd is None):
        parser.error("supply --allow and a command")
    try:
        rules = Rules(args.allow)
    except ValueError as error:
        parser.error(str(error))
    log = args.log_fd
    if args.log:
        log = os.open(args.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    if args.link_fd is not None:
        serve(socket.socket(fileno=args.link_fd), rules, log, args.parent_fd)
    inner, outer = _pair()
    parent = os.pidfd_open(os.getpid())
    if os.fork() == 0:
        inner.close()
        # Keep no controller descriptor: an open pipe would hide its closure.
        keep = sorted({outer.fileno(), parent, *([log] if log is not None else [])})
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1):
            os.dup2(null, fd)
        low = 3
        for fd in keep:
            os.closerange(low, fd)
            low = fd + 1
        os.closerange(low, 1 << 20)
        serve(outer, rules, log, parent)
    outer.close()
    os.set_inheritable(inner.fileno(), True)
    env = dict(os.environ, BLOODBOX_LINK_FD=str(inner.fileno()), BLOODBOX_LINK_SIDE=str(SIDE))
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    sys.exit(main())
