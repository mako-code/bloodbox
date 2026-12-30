"""Use the optional serial agent under a real distribution init."""
import asyncio
import json
import os
import subprocess
import unittest
import uuid

from bloodbox import AsyncSystem, ROOT, System, ToolError, Volume


ALPINE = ROOT/"build/systems/alpine.ext4"
UBUNTU = ROOT/"build/systems/ubuntu.ext4"
LARGE = os.environ.get("BLOODBOX_TEST_LARGE") == "1"


def name():
    return "svc-" + uuid.uuid4().hex


@unittest.skipUnless(ALPINE.is_file() and (ROOT/"build/bloodbox-agent").is_file(), "make systems")
class SystemAgent(unittest.TestCase):
    def disk(self, path=ALPINE):
        disk = Volume.import_raw(name(), path)
        self.addCleanup(disk.delete)
        return disk

    def test_explicit_opt_in(self):
        disk = self.disk()
        with System(disk, kernel=None) as none:
            with self.assertRaises(ValueError):
                none.wait_agent()
            self.assertFalse(none.exec("true")["ok"])
            none.expect(b"bb# ", timeout_ms=30000)
            self.assertFalse(none.info()["port_connected"])
            self.assertTrue(none.shell("test ! -e /workspace")["ok"])
        with System(disk, kernel=None, port="agent") as vm:
            for bad in (dict(timeout_ms=0), dict(max_bytes=0), dict(poll_ms=120001)):
                with self.assertRaises(ValueError):
                    vm.wait_agent(**bad)
            self.assertFalse(vm.exec("touch forbidden")["ok"])
            with self.assertRaises(ToolError):
                vm.port_io(b"data")
            vm.wait_agent()
            self.assertEqual(vm.wait_agent(), b"")
            self.assertTrue(vm.exec("test ! -e forbidden")["ok"])
            self.assertFalse(vm.call("changes")["ok"])
            self.assertFalse(vm.call("original", path="test")["ok"])
            self.assertEqual(vm.info()["console_dropped_bytes"], 0)

    def verify_service(self, disk, kernel, cpus, console, transport):
        marker = name()
        with System(disk, kernel=kernel, cpus=cpus, port="agent", transport=transport,
                    boot_args=f"quiet loglevel=3 bb_tag={marker}", console=console) as vm:
            # The operator shell and tool service are independent systemd
            # units and can become ready in either order. We will use both.
            vm.expect(b"bb# ", timeout_ms=60000)
            vm.wait_agent()
            info = vm.info()
            self.assertEqual(info["serial_port"], "agent")
            self.assertTrue(info["port_connected"])
            proof = vm.checked("exec", cmd="id -u; id -g; id -G; id -un; pwd; cat /proc/1/comm; "
                               "grep -E '^(Cap|NoNewPrivs)' /proc/self/status; cat /proc/self/cgroup")
            lines = proof["stdout"].splitlines()
            self.assertEqual(lines[:6], ["55000", "55000", "55000", "bb-agent", "/workspace",
                                         "systemd" if kernel else "init"])
            self.assertEqual([int(l.split()[1], 16) for l in lines[6:11]], [0]*5)
            self.assertEqual(lines[11].split(), ["NoNewPrivs:", "1"])
            self.assertTrue(lines[12].endswith("/bloodbox/bb-tools"), proof)
            self.assertTrue(vm.exec("test ! -r /root && test ! -w /etc/passwd")["ok"])
            plan = vm.run_steps([dict(op="write", path="branch.txt", data="live"),
                                 dict(op="exec", cmd="id -un && cat branch.txt"),
                                 dict(op="read", path="branch.txt")], dry_run=True)
            self.assertTrue(plan["ok"] and plan["rolled_back"], plan)
            self.assertEqual([x["stdout"] for x in plan["results"]], ["", "bb-agent\nlive", "live"])
            self.assertTrue(vm.exec("test ! -e branch.txt")["ok"])
            mixed = bytes(range(256))*1024
            reply = vm.exec_bytes(["sh", "-c", "cat; head -c 262144 /dev/zero >&2"], stdin=mixed)
            self.assertTrue(reply["ok"] and reply["stdout"] == mixed and reply["stderr"] == bytes(len(mixed)))
            cut = vm.exec("printf 123456789; printf abcdefghi >&2", limit=5, capture="head_tail")
            self.assertEqual((cut["stdout"], cut["stderr"]), ("12789", "abghi"))
            self.assertEqual(cut["stdout_total_bytes"], 9)
            vm.write_many({"script": "printf one", "version": "1"})
            batch = vm.exec_many(["sh script", "echo 2 >version", "exit 4"])
            self.assertTrue(batch["rolled_back"])
            self.assertEqual(vm.read("version"), "1")
            vm.put("blob", mixed*5)
            self.assertTrue(vm.get("blob") == mixed*5)
            self.assertTrue(vm.agent_shell("val=inside")["ok"])
            self.assertEqual(vm.agent_shell("printf %s $val")["stdout"], "inside")
            vm.checked("cell_close")
            # The worker must not kill init, the operator shell, or an
            # independent long-lived process on timeout.
            with vm.popen("printf ready; cat") as process:
                self.assertEqual(process.io(wait_ms=2000).stdout, b"ready")
                result = vm.exec("sleep 30", timeout_ms=50)
                self.assertTrue(result["timed_out"])
                self.assertEqual(result["code"], 124)
                self.assertEqual(process.io(b"still here", wait_ms=2000).stdout, b"still here")
            self.assertEqual(vm.processes(), [])
            self.assertEqual(vm.shell("printf operator")["stdout"], "operator")
            self.assertIn(marker, vm.checked("exec", cmd="cat /proc/cmdline")["stdout"])
            self.assertFalse(vm.exec("exit 123")["ok"])
            vm.pause()
            with self.assertRaises(ToolError):
                vm.checked("exec", cmd="true")
            vm.resume()
            self.assertEqual(vm.info()["console_dropped_bytes"], 0)
            reason = vm.wait_halt("poweroff\n", timeout_ms=60000)
            self.assertEqual(reason.reason, "poweroff")
            self.assertFalse(vm.info()["port_connected"])
            vm.power_cycle()
            vm.wait_agent()
            self.assertIn(marker, vm.checked("exec", cmd="cat /proc/cmdline")["stdout"])
            self.assertTrue(vm.get("blob") == mixed*5)

    def test_busybox_init(self):
        self.verify_service(self.disk(), None, 1, "ttyS0", "pipe")

    def test_interleaved_console_and_agent(self):
        # A partial hvc write can leave Linux waiting for the descriptor
        # completion. Switching devices must still resume that descriptor.
        disk = self.disk()
        for console, cpus in (("hvc0", 1), ("hvc0", 4), ("ttyS0", 1)):
            with self.subTest(console=console, cpus=cpus), System(
                    disk, kernel=None, cpus=cpus, console=console, port="agent") as vm:
                vm.expect(b"bb# ", timeout_ms=30000)
                vm.wait_agent()
                self.assertTrue(vm.shell("stty -echo")["ok"])
                vm.expect(b"bb# ")
                size = 51711
                data = f"head -c {size} /dev/zero | tr '\\000' X; printf END; touch /tmp/sent\n"
                first = vm.console(data, limit=7, wait_ms=5000)
                self.assertEqual((first.data, first.accepted), (b"X"*7, len(data)))
                done = vm.exec("while ! test -e /tmp/sent; do sleep .01; done; printf finished",
                               timeout_ms=15000)
                self.assertEqual(done["stdout"], "finished", done)
                rest = vm.expect(b"END", timeout_ms=15000)
                missing = vm.info()["console_dropped_bytes"]
                self.assertGreater(missing, 0)
                self.assertEqual(rest, b"X"*(size - missing - 7) + b"END")

    def test_raw_port_retains_all_console_output(self):
        with System(self.disk(), kernel=None, console="hvc0", port="raw") as vm:
            vm.expect(b"bb# ", timeout_ms=30000)
            self.assertTrue(vm.shell("stty -echo")["ok"])
            vm.expect(b"bb# ")
            command = ("for dev in /sys/class/virtio-ports/*; do "
                       "if grep -Fqx org.bloodbox.port \"$dev/name\" 2>/dev/null; then "
                       "exec 9<>\"/dev/$(basename \"$dev\")\"; break; fi; done; "
                       "head -c 51711 /dev/zero | tr '\\000' X; printf READY >&9; printf END\n")
            first = vm.console(command, limit=7, wait_ms=5000)
            self.assertEqual((first.data, first.accepted), (b"X"*7, len(command)))
            console = bytearray(first.data)
            for _ in range(10):
                part = vm.port_io(wait_ms=2000, until=b"READY")
                if part.data:
                    self.assertEqual(part.data, b"READY")
                    break
                self.assertTrue(part.console_full)
                console.extend(vm.console(wait_ms=10, limit=8192).data)
            else:
                self.fail("console and raw port made no progress")
            console.extend(vm.expect(b"END"))
            self.assertEqual(console, b"X"*51711 + b"END")
            self.assertEqual(vm.info()["console_dropped_bytes"], 0)

    @unittest.skipUnless(LARGE and UBUNTU.is_file(), "make verify")
    def test_systemd(self):
        self.verify_service(self.disk(UBUNTU), "ubuntu", 4, "hvc0", "auto")

    def test_tool_state_across_restores(self):
        disk = self.disk()
        def verify(guest, value):
            self.assertTrue(guest.info()["port_connected"])
            self.assertEqual(guest.read("x"), "before")
            self.assertEqual(guest.agent_shell("printf %s $token")["stdout"], "base")
            self.assertTrue(guest.agent_shell("token=private")["ok"])
            guest.write("x", value)
            self.assertEqual(guest.read("x"), value)

        with System(disk, kernel=None, cpus=4, console="hvc0", port="agent") as vm:
            vm.wait_agent()
            vm.write("x", "before")
            self.assertTrue(vm.agent_shell("token=base")["ok"])
            vm.mark()
            verify(vm, "trial")
            vm.rewind()
            vm.unmark()
            with vm.template(storage="file") as seed, seed.branch() as fork:
                verify(fork, "fork")
            tag = name()
            vm.snapshot(tag)
            snap = next(s for s in vm.snapshots() if s.name == tag)
            self.addCleanup(snap.delete)
            verify(vm, "parent")
        with snap.branch() as restored:
            verify(restored, "named")
            restored.power_cycle(force=True)
            restored.wait_agent()
            self.assertEqual(restored.info()["serial_port"], "agent")

    def test_cli_exec(self):
        disk = self.disk()
        p = subprocess.run([ROOT/"bloodbox","system","exec",disk.name,
                            "id -u; printf err >&2; exit 9","--fast"], capture_output=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (9, b"55000\n", b"err"))

    def test_rollouts_and_leases(self):
        with System(self.disk(), kernel=None, cpus=4, port="agent") as vm:
            with vm.template(storage="file") as unstarted:
                self.assertFalse(unstarted.service)
                with self.assertRaises(ValueError):
                    unstarted.pool(1, probe="printf unexpected")
                with self.assertRaises(ValueError):
                    unstarted.rollouts(1)
            vm.wait_agent()
            vm.write("token", "initial")
            vm.agent_shell("val=parent")
            self.assertTrue(vm.trial("val=attempt; echo other >token", language="shell")["ok"])
            with vm.template(storage="file") as seed:
                self.assertTrue(seed.service)
                with seed.pool(2, probe="echo probe >token", warmup="cat token >second") as pool:
                    with pool.acquire(timeout=15) as guest:
                        self.assertEqual(guest.read("second"), "initial")
                        self.assertEqual(guest.exec("id -u")["stdout"], "55000\n")
                        guest.write("token", "one-shot")
                    with pool.acquire(timeout=15) as guest:
                        self.assertEqual(guest.read("token"), "initial")
                with seed.rollouts(2, warmup="echo worker >token") as workers:
                    results = workers.map([f"cat token; printf {i} >token; cat token" for i in range(12)])
                    self.assertEqual([r["stdout"] for r in results], [f"initial{i}" for i in range(12)])
                    self.assertTrue(all(r["ok"] and "rewind_us" in r for r in results))
                    self.assertTrue(workers.run("echo lost >token; sleep 20", timeout_ms=100)["timed_out"])
                    outcome = workers.steps([dict(op="read", path="token"),
                                             dict(op="shell", source='printf "%s" "$val"; val=changed')])
                    self.assertEqual([r["stdout"] for r in outcome.replies], ["initial", "parent"])
                    self.assertEqual(workers.run("printf %s $val", language="shell")["stdout"], "parent")
                    with self.assertRaises(ValueError):
                        workers.steps([dict(op="exec",cmd="true")], changes=True)
            self.assertEqual(vm.read("token"), "initial")
            self.assertEqual(vm.agent_shell("printf %s $val")["stdout"], "parent")

    def mcp(self, disk, requests, *options):
        lines = [dict(jsonrpc="2.0", method="initialize", id=0, params={}),
                 dict(jsonrpc="2.0", method="notifications/initialized"),
                 dict(jsonrpc="2.0", method="tools/list", id=1)]
        for i, (tool, arguments) in enumerate(requests, 2):
            lines.append(dict(jsonrpc="2.0", method="tools/call", id=i,
                              params=dict(name=tool, arguments=arguments)))
        p = subprocess.run([ROOT/"bloodbox","system","mcp",disk.name,*options], cwd=ROOT.parent,
                           input="".join(json.dumps(s)+"\n" for s in lines),
                           text=True, capture_output=True, timeout=90)
        self.assertEqual(p.returncode, 0, p.stderr)
        replies = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], list(range(2 + len(requests))))
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "bloodbox")
        catalog = {item["name"] for item in replies[1]["result"]["tools"]}
        self.assertTrue({"read","write","exec","process_start","mark","rewind","shell"} <= catalog)
        self.assertFalse({"snapshot","original","changes","console","port_io","power_cycle",
                          "restore","delete","template","put","get","stop","info"} & catalog)
        return [r.get("error") or json.loads(r["result"]["content"][0]["text"]) for r in replies[2:]]

    def test_mcp_scope_and_snapshots(self):
        disk = self.disk()
        forbidden = ["snapshot","console","power_cycle","port_io","restore","changes","original","delete"]
        replies = self.mcp(disk, [(op, {}) for op in forbidden] + [
            ("exec", {"cmd":"touch bad","op":"console"}),
            ("exec", {"cmd":"test ! -e bad && id -u"}),
            ("mark", {}), ("write", {"path":"attempt","data":"private"}),
            ("read", {"path":"attempt"}), ("rewind", {}), ("unmark", {}),
            ("shell", {"source":"test ! -e attempt && id -un"})], "--fast", "--console", "hvc0")
        self.assertTrue(all(r["code"] == -32602 for r in replies[:len(forbidden)+1]), replies)
        self.assertEqual([r["code"] for r in replies[-7:]], [0]*7, replies)
        self.assertEqual([replies[n]["stdout"] for n in (-7,-4,-1)], ["55000\n","private","bb-agent\n"])
        with System(disk, kernel=None, port="agent") as vm:
            vm.wait_agent()
            vm.write("token", "ready")
            tag = name()
            vm.snapshot(tag)
            self.addCleanup(next(s for s in vm.snapshots() if s.name == tag).delete)
        replies = self.mcp(disk, [("rewind", {}), ("read", {"path":"token"})],
                           "--fast", "--snapshot", tag, "--boot-timeout-ms", "1")
        self.assertIn("mark first", replies[0]["error"])
        self.assertEqual(replies[1]["stdout"], "ready")

    def test_mcp_wait_deadline(self):
        disk = self.disk()
        # A tiny operator budget must not fall through to a root shell,
        # replay work, or interleave any boot output with JSON-RPC.
        replies = self.mcp(disk, [("exec", {"cmd":"id"}), ("mark", {})],
                           "--fast", "--boot-timeout-ms", "1")
        for item in replies:
            self.assertIn("system agent unavailable", item["error"])
            self.assertNotEqual(item["code"], 0)

    def test_system_catalog_selection(self):
        disk = self.disk()
        command = [ROOT/"bloodbox", "system", "mcp", disk.name, "--fast", "--tools"]
        for unsupported in ("exec,changes", "original", "console"):
            p = subprocess.run([*command, unsupported], input="{}\n", text=True,
                               capture_output=True, timeout=10)
            self.assertEqual((p.returncode, p.stdout), (2, ""))
        frames = [dict(method="initialize"), dict(method="tools/list"),
                  dict(method="tools/call", params=dict(name="write", arguments=dict(path="a", data="b"))),
                  dict(method="tools/call", params=dict(name="exec", arguments=dict(cmd="id -u")))]
        p = subprocess.run([*command, "exec"], capture_output=True, text=True, timeout=60, check=True,
                           input="".join(json.dumps(dict(jsonrpc="2.0", id=i, **req))+"\n"
                                         for i,req in enumerate(frames)))
        results = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual([t["name"] for t in results[1]["result"]["tools"]], ["exec"])
        self.assertEqual(results[2]["error"]["code"], -32602)
        self.assertEqual(json.loads(results[3]["result"]["content"][0]["text"])["stdout"], "55000\n")

    @unittest.skipUnless(LARGE and UBUNTU.is_file(), "make verify")
    def test_mcp_systemd(self):
        replies = self.mcp(self.disk(UBUNTU), [
            ("process_start", {"process":9182,"cmd":"cat"}),
            ("exec", {"cmd":"cat /proc/1/comm; id -u"}),
            ("process_io", {"process":9182,"stdin":"live","wait_ms":5000}),
            ("process_close", {"process":9182})], "--cpus", "4", "--memory", "768")
        self.assertEqual([r["code"] for r in replies], [0]*4, replies)
        self.assertEqual(replies[1]["stdout"], "systemd\n55000\n")
        self.assertEqual(replies[2]["stdout"], "live")

    def test_async_service(self):
        async def run(disk):
            async with AsyncSystem(disk, kernel=None, port="agent") as vm:
                await vm.wait_agent()
                self.assertEqual((await vm.agent_shell("printf async"))["stdout"], "async")
                self.assertEqual((await vm.exec("id -u"))["stdout"], "55000\n")
                async with await vm.template(storage="file") as seed:
                    async with await seed.pool(1, probe="id", warmup="echo ready >warm") as pool:
                        async with pool.acquire(timeout=15) as child:
                            self.assertEqual(await child.read("warm"), "ready\n")
                    async with await seed.rollouts(1) as group:
                        replies = await group.map(["touch lost", "test ! -e lost && id -un"])
                        self.assertEqual(replies[1]["stdout"], "bb-agent\n")
                with self.assertRaises(ToolError):
                    await vm.port_io()
        asyncio.run(run(self.disk()))
