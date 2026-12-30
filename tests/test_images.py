"""Opt-in real developer workloads. Install with scripts/dev-images.sh."""
import unittest

from bloodbox import Box, ROOT


def image(name):
    return unittest.skipUnless((ROOT / "build" / f"{name}.sqfs").exists(), f"optional {name} image")


class DeveloperImages(unittest.TestCase):
    @image("debian")
    def test_debian(self):
        with Box("debian") as vm:
            vm.checked("exec", cmd='. /etc/os-release && test "$ID" = debian && test "$(id -u)" = 1000')

    @image("python")
    def test_python_pty_and_loopback(self):
        with Box("python", memory=128) as vm:
            code = """
import os, pty, socket
master, slave = pty.openpty()
assert os.isatty(slave)
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen()
client = socket.create_connection(server.getsockname())
peer, _ = server.accept()
peer.sendall(b"hello")
print(client.recv(5).decode())
"""
            result = vm.checked("exec", argv=["python", "-B", "-"], stdin=code)
            self.assertEqual(result["stdout"], "hello\n")

    @image("node")
    def test_node_server(self):
        with Box("node", memory=256) as vm:
            vm.write("server.js", """
const http = require("node:http");
const server = http.createServer((req, res) => res.end("42"));
server.listen(0, "127.0.0.1", async () => {
    const url = "http://127.0.0.1:" + server.address().port;
    const result = await fetch(url);
    console.log(await result.text());
    server.close();
});
""")
            result = vm.checked("exec", argv=["node", "server.js"], timeout_ms=30000)
            self.assertEqual(result["stdout"], "42\n")

    @image("gcc")
    def test_c_and_git(self):
        with Box("gcc", memory=512) as vm:
            vm.write("hello.c", '#include <stdio.h>\nint main(void){ puts("hello"); }\n')
            result = vm.checked("exec", cmd="git init -q && git add hello.c && "
                                "git diff --cached --name-only && gcc -O2 -Wall -o hello hello.c && ./hello",
                                timeout_ms=30000)
            self.assertEqual(result["stdout"], "hello.c\nhello\n")

    @image("golang")
    def test_go_compile_and_edit(self):
        with Box("golang", memory=768) as vm:
            vm.write("main.go", 'package main\nfunc main(){println(7 - 3)}\n')
            for expected in ("4", "10"):
                vm.checked("exec", argv=["/usr/local/go/bin/go", "build", "-o", "main", "main.go"],
                           env={"GOMAXPROCS": "1", "GOPROXY": "off"}, timeout_ms=120000)
                result = vm.checked("exec", argv=["./main"])
                self.assertEqual(result["stderr"].strip(), expected)
                if expected == "4":
                    vm.edit("main.go", "7 - 3", "7 + 3")

    @image("rust")
    def test_rust_cargo_offline(self):
        env = {
            "PATH": "/usr/local/cargo/bin:/usr/bin:/bin",
            "CARGO_HOME": "/usr/local/cargo", "RUSTUP_HOME": "/usr/local/rustup",
            "CARGO_NET_OFFLINE": "true", "CARGO_BUILD_JOBS": "1",
        }
        with Box("rust", memory=768) as vm:
            vm.write("Cargo.toml", '[package]\nname="calc"\nversion="1.0.0"\nedition="2024"\n')
            vm.checked("exec", cmd="mkdir src")
            vm.write("src/lib.rs", """
pub fn total(a: i32, b: i32) -> i32 { a - b }
#[test] fn sums() { assert_eq!(total(7, 3), 10); }
""")
            test = ["cargo", "test", "--offline", "--lib"]
            first = vm.exec(test, env=env, timeout_ms=120000)
            self.assertIn("test sums ... FAILED", first["stdout"], first)
            self.assertFalse(first["ok"])
            vm.edit("src/lib.rs", "a - b", "a + b")
            last = vm.checked("exec", argv=test, env=env, timeout_ms=120000)
            self.assertIn("1 passed", last["stdout"])

    @image("java")
    def test_java_threads_and_snapshot(self):
        path = "/opt/java/openjdk/bin/"
        with Box("java", memory=512) as vm:
            vm.write("Rollout.java", """
import java.util.concurrent.*;
import java.util.stream.*;
class Rollout {
    public static void main(String[] args) throws Exception {
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            var work = IntStream.rangeClosed(1, 2000)
                .mapToObj(i -> pool.submit(() -> i)).toList();
            long sum = 0;
            for (var n : work) sum += n.get();
            if (sum != 2001000) throw new AssertionError(sum);
            System.out.println("ok " + sum);
        }
    }
}
""")
            vm.checked("exec", argv=[path+"javac","-J-Xmx128m","Rollout.java"], timeout_ms=60000)
            vm.mark()
            args = [path+"java","-Xmx96m","-XX:ActiveProcessorCount=2","Rollout"]
            for _ in range(2):
                result = vm.checked("exec", argv=args, timeout_ms=30000)
                self.assertIn("ok 2001000\n", result["stdout"])
                vm.checked("exec", cmd="rm Rollout.class")
                vm.rewind()
            vm.unmark()

    @image("ruby")
    def test_ruby_loopback(self):
        with Box("ruby", memory=192) as vm:
            vm.write("echo.rb", """
require "socket"
require "json"
server = TCPServer.new("127.0.0.1", 8844)
loop do
  client = server.accept
  raw = client.read
  unless raw.empty?
    client.write(JSON.generate(JSON.parse(raw).map { |i| i * 2 }))
  end
  client.close
end
""")
            with vm.start_job(["ruby","echo.rb"]):
                vm.wait_port(8844, timeout_ms=20000)
                self.assertEqual(vm.tcp(8844, "[3,6,9]")["stdout"], "[6,12,18]")
                self.assertEqual(vm.tcp(8844, "[-1,1]")["stdout"], "[-2,2]")
