import { strict as assert } from "node:assert"
import { execFileSync } from "node:child_process"
import { randomUUID } from "node:crypto"
import { existsSync } from "node:fs"
import { test } from "node:test"
import { Box, System, ToolError } from "../sdk/bloodbox.mjs"

const linux = process.platform === "linux"

test("Linux metrics leave a paused guest unchanged", {skip:!linux}, async () => {
  const box = await Box.open()
  try {
    await box.pause()
    const before = await box.metrics()
    assert.ok(before.cpu_us > 0 && before.elapsed_us > 0)
    assert.deepEqual((await box.metrics()).vcpu, before.vcpu)
    await box.resume()
    await box.write("token", "resume")
    const after = await box.metrics()
    assert.equal(after.instance, before.instance)
    assert.ok(after.cpu_us > before.cpu_us)
    if (before.vcpu) assert.ok(after.vcpu.exits > before.vcpu.exits)
  } finally { await box.close() }
})

test("Linux clock policy and suspended time follow the controller", {skip:!linux}, async () => {
  for (const clock of ["active", "wall"]) {
    const vm = await Box.open("alpine", {clock})
    try {
      await vm.exec("true")
      const before = await vm.info()
      assert.equal(before.clock, clock)
      await new Promise(resolve => setTimeout(resolve, 40))
      await vm.advance(1)
      const delta = (await vm.info()).suspended_us - before.suspended_us
      assert.ok(clock === "active" ? delta >= 30000 : delta === 0)
      const child = await vm.fork()
      try { assert.equal((await child.info()).clock, clock) } finally { await child.close() }
    } finally { await vm.close() }
  }
  assert.throws(() => new Box("alpine", {clock:"invalid"}), /clock/)
})

test("standalone incremental and full checkpoints report RAM writes", {skip:!linux}, async () => {
  const vm = await Box.open()
  const first = randomUUID(), second = randomUUID()
  try {
    await vm.write("token", "first")
    const full = await vm.snapshot(first, {incremental:false})
    assert.equal(full.snapshot_method, "full")
    assert.equal(full.reflink, false)
    assert.ok(full.ram_written_bytes > 0)
    await vm.write("token", "second")
    const next = await vm.park(second)
    if (next.snapshot_method === "previous") {
      assert.equal(next.reflink, true)
      assert.ok(next.ram_written_bytes < full.ram_written_bytes)
    }
    await vm.delete(first)
    await vm.restore(second)
    assert.equal(await vm.read("token"), "second")
  } finally {
    for (const name of [first, second]) await vm.call("delete", {name})
    await vm.close()
  }
})

test("serialized batches apply or roll back before overlapping callers", {skip:!linux}, async () => {
  const vm = await Box.open()
  try {
    await vm.write("file","old")
    const first = vm.batch([{op:"write",path:"file",data:"failed"},
                            {op:"exec",cmd:"sleep 0.02; exit 23"},{op:"read",path:"file"}], {atomic:true})
    const after = vm.read("file")
    const next = vm.batch([{op:"write",path:"file",data:"new"}],{atomic:true})
    const latest = vm.read("file")
    const [replies,before,commit,final] = await Promise.all([first,after,next,latest])
    assert.equal(replies[1].code,23)
    assert.equal(replies[2].stdout,"failed")
    assert.equal(before,"old")
    assert.equal(commit[0].ok,true)
    assert.equal(final,"new")
    await vm.mark()
    const [nested] = await vm.batch([{op:"exec",cmd:"touch crossed"}],{atomic:true})
    assert.equal(nested.ok,true)
    assert.equal((await vm.exec("test -e crossed")).code,0)
    assert.equal((await vm.info()).savepoint_depth,0)
    await vm.rewind()
    assert.equal((await vm.exec("test ! -e crossed")).code,0)
    await vm.unmark()
    await vm.pause()
    assert.equal((await vm.info()).state,"paused")
    await vm.resume()
    await vm.stop()
    assert.equal((await vm.info()).state,"stopped")
    await vm.boot()
    await assert.rejects(vm.read("file"), ToolError)
    const snapshot = randomUUID()
    await vm.write("a","parked")
    await vm.park(snapshot)
    try {
      assert.equal((await vm.info()).state,"stopped")
      await vm.restore(snapshot)
      assert.equal(await vm.read("a"),"parked")
    } finally { await vm.delete(snapshot) }
    const last = vm.batch([{op:"exec",cmd:"echo drained"}],{atomic:true})
    const close = vm.close()
    assert.equal((await last)[0].stdout,"drained\n")
    await close
  } finally { await vm.close() }
})

test("ordered job waves respect slot ownership and deadlines", {skip:!linux}, async () => {
  const vm = await Box.open("ubuntu")
  try {
    const held = await vm.startJob("sleep 120", {slot:2})
    await assert.rejects(vm.parallel(["echo started","echo occupied"],{concurrency:2}), ToolError)
    assert.deepEqual((await vm.jobs()).map(j => j.slot),[2])
    const r = await vm.parallel(["printf first", {cmd:'printf "$N"', env:{N:"second"}},
                                  {argv:["cat"], stdin:"third"}, "exit 12",
                                  ["sh","-c","printf fifth"], "sleep 10"],
                                 {firstSlot:3, concurrency:3, timeout_ms:250})
    assert.deepEqual(r.map(x => x.stdout), ["first","second","third","","fifth",""])
    assert.deepEqual(r.map(x => x.code),[0,0,0,12,0,124])
    assert.equal(r[5].timed_out,true)
    await vm.advance(1)
    assert.equal((await held.poll()).running,true)
    await held.stop()
    assert.deepEqual(await vm.jobs(),[])
    await assert.rejects(vm.parallel(["bad"],{firstSlot:8,concurrency:2}),RangeError)
  } finally { await vm.close() }
})

const python = existsSync("build/python.sqfs")
test("disposable Python cells inherit a warm interpreter", {skip:!linux||!python}, async () => {
  const vm = await Box.open("python",{memory:128})
  try {
    assert.equal((await vm.python("nums=[2,3]")).ok, true)
    const r = await vm.python("nums.append(7); print(sum(nums)); raise SystemExit(29)", {forked:true})
    assert.deepEqual([r.code,r.running,r.stdout],[29,true,"12\n"])
    assert.equal((await vm.python("print(sum(nums))")).stdout,"5\n")
  } finally { await vm.close() }
})
test("HTTP stays on guest loopback and preserves binary and chunked responses", {skip:!linux||!python}, async () => {
  const vm = await Box.open("python",{memory:128})
  try {
    const job = await vm.startJob(["python","-c", String.raw`
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        data = self.rfile.read(int(self.headers['content-length']))
        self.send_response(201)
        self.send_header('X-Guest',self.headers['X-Message'])
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self.send_response(200)
        self.send_header('Transfer-Encoding','chunked')
        self.end_headers()
        self.wfile.write(b'2\r\nok\r\n2\r\n!!\r\n0\r\n\r\n')
HTTPServer(('127.0.0.1',8234),Handler).serve_forever()
`])
    await vm.waitPort(8234)
    const data = Buffer.from([8,0,1,255,194])
    const reply = await vm.http(8234,"/x",{method:"POST",body:data,headers:{"X-Message":"from guest"}})
    assert.equal(reply.status,201)
    assert.equal(reply.headers.get("x-guest"),"from guest")
    assert.deepEqual(Buffer.from(await reply.arrayBuffer()),data)
    assert.equal(await (await vm.http(8234)).text(),"ok!!")
    await assert.rejects(vm.http(8234,"/",{max_bytes:20}),RangeError)
    await assert.rejects(vm.http(8234,"/",{headers:{host:"elsewhere"}}),TypeError)
    await assert.rejects(vm.http(8234,"https://outside.invalid/"),TypeError)
    await job.stop()
  } finally { await vm.close() }
})

const systems = existsSync("build/systems/alpine.ext4") && existsSync("build/vmlinux-system")

test("the named Virtio port carries binary frames separate from the terminal",
     {skip:!linux||!systems, timeout:60000}, async () => {
  const disk = randomUUID()
  execFileSync("./bloodbox",["volume","import",disk,"build/systems/alpine.ext4"])
  try {
    assert.throws(() => new System(disk,{port:"bad"}),TypeError)
    const vm = await System.open(disk,{kernel:null,port:"raw",console:"hvc0",cpus:2})
    try {
      await assert.rejects(vm.waitAgent(), /agent port/)
      await assert.rejects(vm.portIO(Buffer.alloc(262145)),RangeError)
      await assert.rejects(vm.portIO("",{until:""}),RangeError)
      await vm.expect("bb# ",{timeout_ms:30000})
      const start = await vm.shell('for dev in /sys/class/virtio-ports/*; do ' +
        'if grep -Fqx org.bloodbox.port "$dev/name" 2>/dev/null; then ' +
        'exec 9<>"/dev/$(basename "$dev")"; printf YES.NOW >&9; cat <&9 >&9 & break; fi; done')
      assert.equal(start.code,0)
      const first = await vm.portIO("",{until:".",wait_ms:2000})
      assert.equal(String(first.data),"YES.")
      assert.equal(first.console_full,false)
      assert.equal(first.connected,true)
      const wire = Buffer.from(Array.from({length:262144},(_,i) => i&255))
      const a = await vm.portIO(wire,{wait_ms:3000,limit:117})
      assert.equal(String(a.data.subarray(0,3)),"NOW")
      assert.deepEqual(a.data.subarray(3),wire.subarray(0,114))
      await vm.mark()
      for (let i=0;i<2;i++) {
        const tail = await vm.portIO(wire.subarray(a.accepted),{limit:wire.length-114,wait_ms:3000})
        assert.equal(a.accepted + tail.accepted,wire.length)
        assert.deepEqual(tail.data,wire.subarray(114))
        if (i===0) await vm.rewind()
      }
      await vm.unmark()
      const stream = Buffer.concat([wire,wire,Buffer.from("finished")])
      assert.deepEqual(await vm.portExpect("finished",{data:stream}),stream)
    } finally { await vm.close() }
  } finally { execFileSync("./bloodbox",["volume","delete",disk]) }
})

test("system tools run as the guest service user, including in snapshot branches",
     {skip:!linux||!systems, timeout:60000}, async () => {
  const disk = randomUUID()
  execFileSync("./bloodbox",["volume","import",disk,"build/systems/alpine.ext4"])
  try {
    const vm = await System.open(disk,{kernel:null,port:"agent",console:"ttyS0"})
    try {
      await assert.rejects(vm.waitAgent({max_bytes:0}),RangeError)
      assert.equal((await vm.exec("touch absent")).ok,false)
      await vm.waitAgent()
      assert.equal((await vm.info()).port_connected,true)
      await assert.rejects(vm.portIO(),ToolError)
      assert.equal((await vm.exec("test ! -e absent && id -u")).stdout,"55000\n")
      const data = Buffer.from([0,255,1,128,10])
      await vm.write("bytes",data)
      assert.deepEqual(await vm.read("bytes",{binary:true}),data)
      assert.equal((await vm.execMany(["echo from-vm","cat /proc/1/comm"])).results[1].stdout,"init\n")
      assert.equal((await vm.agentShell("x=kept")).ok,true)
      const child = await vm.fork()
      try {
        assert.equal((await child.agentShell("printf %s $x")).stdout,"kept")
        await child.write("bytes","changed")
        assert.deepEqual(await vm.read("bytes",{binary:true}),data)
      } finally { await child.close() }
      await vm.cellClose()
      const pipe = await vm.popen("cat")
      try {
        assert.deepEqual((await pipe.communicate(data)).stdout,data)
      } finally { await pipe.close() }
    } finally { await vm.close() }
  } finally { execFileSync("./bloodbox",["volume","delete",disk]) }
})
test("Virtio console preserves pending bytes across a live fork", {skip:!linux||!systems}, async () => {
  const root = randomUUID()
  execFileSync("./bloodbox", ["volume","import",root,"build/systems/alpine.ext4"])
  try {
    await assert.rejects(System.open(root,{kernel:null,console:"tty1"}), TypeError)
    const vm = await System.open(root,{kernel:null,console:"hvc0",cpus:2})
    try {
      await vm.expect("bb# ", {timeout_ms:30000})
      assert.equal((await vm.info()).console, "hvc0")
      assert.equal((await vm.shell("stty -echo; tty")).stdout.trim(), "/dev/hvc0")
      await vm.expect("START", {data:"printf START; head -c 36000 /dev/zero; printf END\n"})
      assert.deepEqual(Buffer.from((await vm.console("",{limit:59,wait_ms:2000})).data),Buffer.alloc(59))
      const child = await vm.fork()
      try {
        for (const guest of [child,vm]) {
          assert.equal((await guest.info()).console, "hvc0")
          const bytes = await guest.expect("END", {timeout_ms:20000})
          assert.deepEqual(Buffer.from(bytes), Buffer.concat([Buffer.alloc(36000-59),Buffer.from("END")]))
        }
      } finally { await child.close() }
    } finally { await vm.close() }
  } finally { execFileSync("./bloodbox",["volume","delete",root]) }
})

test("a full guest owns its init, serial line and independent writable disks", {skip:!linux||!systems}, async () => {
  const cmd = (...args) => execFileSync("./bloodbox", args, {encoding:"utf8"})
  const disks = []
  const disk = (...args) => {
    const name = randomUUID()
    cmd("volume", args[0], name, ...args.slice(1))
    disks.push(name)
    return name
  }
  try {
    const root = disk("import","build/systems/alpine.ext4")
    const data = disk("create","--size","32")
    const vm = await System.open(root,{drives:[data],kernel:null,cpus:2,diskMode:"memory"})
    try {
      assert.equal((await vm.info()).private_disk,true)
      assert.deepEqual((await vm.info()).drive_sizes_mib,[128,32])
      assert.match(Buffer.from(await vm.expect("bb# ",{timeout_ms:30000})).toString(),/BLOODBOX-CONSOLE/)
      const first = await vm.info()
      assert.equal(first.console,"ttyS0")
      assert.match(first.generation_id,/^[0-9a-f]{32}$/)
      await assert.rejects(vm.console("", {until:""}), RangeError)
      await assert.rejects(vm.console("", {until:Buffer.alloc(257)}), RangeError)
      const marker = Buffer.from([65,0,255,90])
      const part = await vm.console("printf 'A\\000\\377Z'; printf 'LATER\\n'\n", {until:marker,wait_ms:2000})
      assert.deepEqual(Buffer.from(part.data).subarray(-4), marker)
      assert.equal(Buffer.from(await vm.expect("LATER")).toString(), "LATER")
      assert.equal((await vm.shell("cat /proc/1/comm")).stdout,"init\n")
      const a = vm.shell("mkdir /data; mount /dev/vdb /data; echo 'a b' >/data/check; sync")
      const b = vm.shell("cat /data/check")
      const c = vm.shell("printf \" 'end'\" >&2; exit 42")
      assert.equal((await a).code,0)
      assert.equal((await b).stdout,"a b\n")
      assert.deepEqual(await c,{ok:false,code:42,stdout:" 'end'",stderr:""})
      await vm.mark()
      await vm.shell("rm /data/check; sync")
      await vm.rewind()
      await vm.unmark()
      assert.notEqual((await vm.info()).generation_id,first.generation_id)
      const child = await vm.fork()
      try {
        assert.ok(child instanceof System)
        assert.equal((await child.info()).private_disk,true)
        assert.equal((await child.shell("cat /data/check")).stdout,"a b\n")
        await child.shell("echo child >/data/check; sync")
        const exported = randomUUID()
        await child.saveDisk(exported,{index:1})
        disks.push(exported)
        const reader = await Box.open("alpine",{volume:exported})
        try { assert.equal((await reader.exec("cat /data/check")).stdout,"child\n") }
        finally { await reader.close() }
      } finally { await child.close() }
      assert.equal((await vm.shell("cat /data/check")).stdout,"a b\n")
      await assert.rejects(vm.console("x".repeat(4097)),RangeError)
      await assert.rejects(vm.expect("missing",{timeout_ms:25}),{name:"TimeoutError"})
      assert.equal((await vm.shell("printf ok")).stdout,"ok")
      const pending = await vm.console("printf 'PING-%s' DONE\n",{wait_ms:25,limit:2})
      assert.equal(pending.accepted,22)
      assert.ok(pending.data.length <= 2)
      const tail = await vm.expect("PING-DONE")
      assert.ok(tail.length > 4)
      await vm.pause()
      await assert.rejects(vm.console(),ToolError)
      await vm.resume()
      const name = randomUUID()
      await vm.park(name)
      try {
        assert.equal((await vm.info()).state,"stopped")
        await vm.restore(name)
        assert.equal((await vm.shell("cat /data/check")).stdout,"a b\n")
      } finally { await vm.delete(name) }
      await assert.rejects(vm.powerCycle({force:"false"}), TypeError)
      await assert.rejects(vm.powerCycle(), ToolError)
      await assert.rejects(vm.waitHalt({timeout_ms:20}), {name:"TimeoutError"})
      const halt = await vm.waitHalt({data:"reboot\n", timeout_ms:20000})
      assert.equal(halt.reason, "reset")
      assert.equal(halt.accepted, 7)
      assert.equal((await vm.info()).halt_reason,"reset")
      await vm.powerCycle()
      await vm.expect("bb# ", {timeout_ms:30000})
      assert.equal((await vm.shell("mount /dev/vdb /data && cat /data/check")).stdout,"a b\n")
    } finally { await vm.close() }
  } finally { for (const id of disks) cmd("volume", "delete", id) }
})

test("TCP state and queued bytes survive forks and rewinds", {skip:!linux||!existsSync("build/python.sqfs")}, async () => {
  const vm = await Box.open("python", {memory:128})
  const server = await vm.startJob(["python","-c",[
    "import socket","s=socket.socket()","s.bind(('127.0.0.1',6013))","s.listen()","c,_=s.accept()",
    "c.sendall(b'hello')","while buf:=c.recv(1024): c.sendall(buf)","c.sendall(b'bye')","c.close()"
  ].join("\n")])
  try {
    const socket = await vm.connect(6013)
    assert.equal(String(await socket.readExactly(2)),"he")
    await vm.mark()
    assert.equal(String(await socket.readExactly(3)),"llo")
    await socket.sendAll(new Uint8Array([0,255,1]))
    assert.deepEqual([...await socket.readExactly(3)],[0,255,1])
    await socket.close()
    await vm.rewind()
    await vm.unmark()
    assert.equal((await vm.connections())[0].received,2)
    const fork = await vm.fork()
    try {
      const other = fork.connection(socket.id)
      assert.equal(String(await other.readExactly(3)),"llo")
      await other.sendAll("child")
      assert.equal(String(await other.readExactly(5)),"child")
      await other.close()
      assert.deepEqual(await fork.connections(),[])
    } finally { await fork.close() }
    assert.equal(String(await socket.readExactly(3)),"llo")
    await assert.rejects(socket.recv(1,{timeout_ms:30}),{name:"StreamTimeout"})
    assert.equal((await socket.shutdownWrite()).writeClosed,true)
    assert.equal(String(await socket.readExactly(3)),"bye")
    assert.equal((await socket.recv()).length,0)
    await socket.close()
    assert.deepEqual(await vm.connections(),[])
  } finally { await server.stop(); await vm.close() }
})

test("the balloon can inflate without automatic free page reports",
  {skip:!linux || !existsSync("build/kernels/ubuntu/initrd"), timeout:60000}, async () => {
    const vm = await Box.open("alpine", {kernel:"ubuntu", pageReporting:false})
    try {
      assert.equal((await vm.info()).balloon.reporting, false)
      assert.equal((await vm.balloon(8, {wait_ms:15000})).actual_pages, 2048)
      const child = await vm.fork()
      try {
        assert.equal((await child.info()).balloon.reporting, false)
        assert.equal((await child.balloon(0, {wait_ms:15000})).actual_pages, 0)
        assert.equal((await vm.info()).balloon.actual_pages, 2048)
      } finally { await child.close() }
    } finally { await vm.close() }
  })

test("KVM translation prefetch respects the RAM budget after restore", {skip:!linux}, async () => {
  const box = await Box.open("alpine")
  try {
    await assert.rejects(box.prefetchMemory(), ToolError)
    assert.throws(() => box.populateMemory(0))
    assert.throws(() => box.populateMemory(10, {offset_mib:-1}))
    assert.throws(() => box.populateMemory(1, {workers:33}))
    await assert.rejects(box.populateMemory(10, {offset_mib:63}), ToolError)
    if ((await box.info()).prefetch) {
      const prepared = await box.populateMemory(4, {offset_mib:24})
      assert.equal(prepared.populated_kib, 4096)
      assert.equal(prepared.prefetched_kib, 4096)
    }
    assert.throws(() => box.prefetchMemory(0))
    assert.throws(() => box.prefetchMemory(1, {workers:33}))
    await assert.rejects(box.prepareWrites(1), ToolError)
    assert.throws(() => box.prepareWrites())
    assert.throws(() => box.prepareWrites(10, {workers:0}))
    assert.throws(() => box.prepareWrites(10, {resident_only:1}))
    assert.throws(() => box.prefetchMemory(10, {resident_only:null}))
    await box.write("token","base")
    const child = await box.fork()
    try {
      if ((await child.info()).prefetch) {
        await assert.rejects(child.populateMemory(1), ToolError)
        assert.equal((await child.prefetchMemory(1, {workers:4})).prefetched_kib, 1024)
        await child.write("token","branch")
        const warm = await child.prepareWrites(11, {workers:32})
        assert.equal(warm.skipped_kib, 0)
        assert.equal(warm.private_kib, 11 * 1024)
        assert.equal(warm.prefetched_kib, warm.private_kib)
        await child.prefetchMemory()
        assert.equal(await child.read("token"),"branch")
        await child.rewind()
        assert.equal(await child.read("token"),"base")
      }
    } finally { await child.close() }
  } finally { await box.close() }
})
