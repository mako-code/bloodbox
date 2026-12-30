#!/usr/bin/env python3
"""Fork a request between an HTTP client, nginx, Python and Redis in four VMs."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import time
import uuid

from measure import Run, ROOT, require, timed, guest, pss
from bloodbox import Cluster

# Each stage keeps its TCP socket open. No reconnects or retries. Every
# response reports the original upstream and Redis client port numbers.
SERVER = r'''import http.server, socket
store = socket.create_connection(("10.77.0.3", 6379), timeout=15)
store.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
reader = store.makefile("rb")
class Service(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Commit the headers and body in one write at end of request. Otherwise
    # the tiny second write can wait for a delayed ACK for the header.
    wbufsize = 65536
    def log_message(self, *args): pass
    def do_POST(self):
        delta = int(self.path[1:])
        assert self.headers["content-length"] == "0"
        store.sendall(("INCRBY total %d\r\n" % delta).encode())
        with open("issued", "w") as out:
            out.write(str(delta))
        answer = reader.readline(64)
        assert answer[:1] == b':' and answer.endswith(b'\r\n'), answer
        body = ("%d %d %d" % (int(answer[1:]), self.client_address[1], store.getsockname()[1])).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
http.server.HTTPServer(("", 8100), Service).serve_forever()
'''
PROXY = r'''worker_processes 1;
pid /workspace/ng.pid;
error_log stderr warn;
events { worker_connections 128; }
http {
    access_log off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
    keepalive_timeout 3600s;
    keepalive_requests 65536;
    upstream api {
        server 10.77.0.4:8100;
        keepalive 4;
        keepalive_timeout 3600s;
        keepalive_requests 65536;
    }
    server {
        listen 8080;
        location / {
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_next_upstream off;
            proxy_pass http://api;
        }
    }
}
'''
CONNECT = '''import http.client
client = http.client.HTTPConnection("10.77.0.5", 8080, timeout=15)
client.connect()
client.auto_open = False
def post(delta):
    client.request("POST", "/"+str(delta), body=b"")
def get():
    res = client.getresponse()
    assert res.status == 200 and not res.will_close, res.status
    return [int(x) for x in res.read().split()] + [client.sock.getsockname()[1]]
post(5)
print(*get())'''
PEERS = ("store", "api", "proxy")


def cell(vm, source):
    result = vm.checked("python", source=source, timeout_ms=30000)
    require(not result["stderr"] and not result["stdout_truncated"], result)
    return list(map(int, result["stdout"].split()))


def prepare(group, stack, kernel, cpus):
    opts = dict(kernel=kernel, memory=384 if kernel else 192, cpus=cpus)
    store = group.add("store", "redis", **opts)
    api = group.add("api", "python", **opts)
    proxy = group.add("proxy", "nginx", **opts)
    client = group.add("client", "python", **opts)
    redis = ["redis-server", "--bind", "127.0.0.1 10.77.0.3", "--dir", "/workspace",
             "--save", "", "--daemonize", "no"]
    stack.enter_context(store.start_job(redis))
    store.wait_port(6379)
    api.write("api.py", SERVER)
    with store.keep_running():
        stack.enter_context(api.start_job(["python3", "-B", "api.py"]))
        api.wait_port(8100)
    proxy.write("nginx.conf", PROXY)
    stack.enter_context(proxy.start_job(["nginx", "-p", "/workspace/", "-c", "nginx.conf",
                                         "-g", "daemon off;", "-e", "stderr"]))
    proxy.wait_port(8080)
    with group.keep_running(*PEERS):
        total, *ports = cell(client, CONNECT)
    require(total == 5 and len(ports) == 3 and min(ports) > 0, (total, ports))
    require(guest(store, "redis-cli get total") == "5\n", "store initialization")
    # Issue the increment while Redis cannot run. The API server must
    # already have sent it when we capture the cross-VM state.
    before = store.info()["rx_packets"]
    with group.keep_running("api", "proxy"):
        cell(client, "post(7)")
        deadline = time.monotonic() + 10
        while api.read("issued") != "7":
            require(time.monotonic() < deadline, "API request did not reach Redis")
            time.sleep(.002)
    require(store.info()["rx_packets"] == before, "the receiver unexpectedly advanced")
    require(group.network()["queued_packets"] > 0, "missing the pending request")
    return ports


def first(group, ports):
    result = cell(group["client"], "print(*get())")
    require(result == [12, *ports], ("pending request or socket identity changed", result, ports))


def train(group, ports):
    with group.keep_running(*PEERS):
        first(group, ports)


def resume(group, ports, delta, requests):
    def rest():
        result = cell(group["client"], f"""
for i in range({requests}):
    post({delta})
    response = get()
    assert response == [12 + (i+1)*{delta}, *{ports!r}], response
print(*response)""")
        require(result == [12 + requests*delta, *ports], result)

    start = time.perf_counter_ns()
    with group.keep_running(*PEERS):
        first(group, ports)
        waited = (time.perf_counter_ns() - start)/1000
        took, _ = timed(rest)
    expected = 12 + requests * delta
    require(guest(group["store"], "redis-cli get total") == f"{expected}\n", "independent Redis total")
    network = group.network()
    dropped = network["dropped"] + sum(group[n].info()["dropped_packets"] for n in group.names)
    require(dropped == 0, f"{dropped} dropped frames")
    return dict(pending_response_us=waited, requests_us=took, mean_request_us=took/requests,
                total=expected, delta=delta, delivered=network["forwarded"], dropped=dropped,
                group_pss_kib=sum(pss(group[n]) for n in group.names))


def run(args):
    opts = ["vmlinux-link", "python.sqfs", "redis.sqfs", "nginx.sqfs", "../bloodbox.py",
            "../sdk/switch.py", "../sdk/cluster.py", "../sdk/cluster_store.py", "../bench/cluster.py"]
    if args.kernel:
        opts += ["kernels/ubuntu/vmlinuz", "kernels/ubuntu/initrd"]
    suite = Run(args.output or ROOT/"bench/results"/("cluster-ubuntu.json" if args.kernel else "cluster.json"),
                opts, __doc__)
    suite.data.update(kernel=args.kernel, cpus_per_vm=args.cpus, requests=args.requests, rounds=args.rounds)
    with ExitStack() as storage:
        with Cluster(4) as group, ExitStack() as processes:
            setup, ports = timed(prepare, group, processes, args.kernel, args.cpus)
            mark, network = timed(group.mark)
            capture, seed = timed(group.template)
            storage.enter_context(seed)
            save, disk = timed(group.snapshot, "services-" + uuid.uuid4().hex)
            storage.callback(disk.delete)
            info = disk.info()
            suite.record("prepare", [dict(setup_us=setup, mark_us=mark, template_us=capture,
                durable_save_us=save, allocated_kib=info["allocated_bytes"]/1024,
                pending_bytes=info["queued_bytes"])], topology=network, ports=ports)
            print("Original request", resume(group, ports, 1, args.requests), flush=True)
            samples = []
            for i in range(args.rounds):
                rewind, _ = timed(group.rewind)
                checks = resume(group, ports, i+2, args.requests)
                samples.append(dict(rewind_us=rewind, first_us=rewind+checks["pending_response_us"], **checks))
            group.unmark()
            suite.record("live-rewind", samples)
        # Both durable and sealed copies are now independent of the original
        # processes. Interleave them and use distinct increments per branch.
        training, trained = timed(seed.trained, lambda g: train(g, ports))
        storage.enter_context(trained)
        suite.record("training", [dict(training_us=training)], pages=trained.trained_pages)
        sources = [("memory", seed), ("disk", disk), ("trained", trained)]
        by_origin = {k: [] for k, _ in sources}
        for i in range(args.rounds):
            order = sources[i%3:] + sources[:i%3]
            for origin, source in order[::1 if i%2 == 0 else -1]:
                branch, child = timed(source.branch)
                with child:
                    checks = resume(child, ports, dict(memory=1000, disk=2000, trained=3000)[origin]+i,
                                    args.requests)
                    by_origin[origin].append(dict(branch_us=branch,
                        first_us=branch+checks["pending_response_us"], **checks))
            print(f"Restores {i+1}/{args.rounds} verified", flush=True)
        for key, samples in by_origin.items():
            suite.record(key, samples)
    suite.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--requests", type=int, default=128)
    parser.add_argument("--cpus", type=int, default=1)
    parser.add_argument("--kernel", choices=["ubuntu"])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    require(1 <= args.rounds <= 256 and 1 <= args.requests <= 1024 and 1 <= args.cpus <= 8,
            "use 1-256 rounds, 1-1024 requests and 1-8 vCPUs per VM")
    run(args)
