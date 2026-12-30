import {strict as assert} from "node:assert"
import {existsSync, readFileSync} from "node:fs"
import {test} from "node:test"
import {execFileSync} from "node:child_process"
import {randomUUID} from "node:crypto"
import {Box, System} from "../sdk/bloodbox.mjs"

const skip = process.platform !== "linux" ||
  !existsSync(new URL("../build/bbtemplates.node", import.meta.url))
const shared = {transport:"shared", spinUs:96, burstUs:64}

test("shared and pipe replies agree for compact and JSON requests", {skip}, async () => {
  const tasks = [
    ["ping",{}], ["read",{path:"absent"}],
    ["write",{path:"a",data:"🐧🐧\0world"}], ["read",{path:"a",offset:4}],
    ["read",{path:"a",limit:4}], ["read",{path:"a",offset:2**35}],
    ["write",{path:"α",data:"λ".repeat(8191)}], ["read",{path:"α",base64:true}],
    ["exec",{cmd:"printf '你好'; printf oops >&2; exit 7"}],
    ["exec",{cmd:"printf 123456789",capture:"head_tail", limit:6}],
    ["exec",{cmd:"cat",stdin:"a\nb"}], ["exec",{argv:["/bin/sh","-c","echo hi"]}],
    ["exec",{cmd:"sleep 0.3",timeout_ms:20}],
    ["shell",{source:"n=27; echo $n"}], ["shell",{source:"echo $((n+8))",forked:true}],
    ["cell_close",{}], ["write",{path:"large",data:"xyz".repeat(80000)}],
    ["read",{path:"large",limit:262144}], ["ping",{}]
  ]
  const run = async options => {
    const vm = await Box.open("alpine", options)
    try {
      assert.equal(vm.transport, options.transport)
      const results = []
      for (const [op, args] of tasks) {
        const {elapsed_us, ...reply} = await vm.call(op, args)
        results.push(reply)
      }
      return results
    } finally { await vm.close() }
  }
  const reference = await run({transport:"pipe"})
  for (const cfg of [{transport:"shared"},shared]) {
    const actual = await run(cfg)
    for (let i=0; i<tasks.length; ++i) assert.deepEqual(actual[i], reference[i], i+" "+tasks[i][0])
  }
})

test("queues, snapshots, templates and close drain in issue order", {skip}, async () => {
  const vm = await Box.open("alpine", {...shared,seedable:true})
  try {
    await vm.write("token","base")
    const seal = vm.sealTemplate()
    const writes = []
    for (let i=0; i<80; ++i) writes.push(vm.write("token",String(i)), vm.read("token"))
    const seed = await seal
    try {
      const replies = await Promise.all(writes)
      for (let i=0; i<80; ++i) assert.equal(replies[2*i+1],String(i))
      const branch = await seed.branch()
      try {
        assert.equal(branch.transport, "shared")
        assert.equal(await branch.read("token"),"base")
        const mutations = await branch.batch([{op:"write",path:"token",data:"mutated"},
          {op:"exec",cmd:"exit 8"}],{atomic:true})
        assert.equal(mutations[1].code,8)
        assert.equal(await branch.read("token"),"base")
      } finally { await branch.close() }
    } finally { seed.close() }
    const answers = [vm.exec("sleep 0.05; echo done"), ...Array.from({length:200},() => vm.read("token"))]
    const end = vm.close()
    const [command,...contents] = await Promise.all(answers)
    assert.equal(command.stdout,"done\n")
    assert.ok(contents.every(x => x==="79"))
    await end
  } finally { await vm.close() }
})

test("long commands yield to timers and cancellation rejects all queued requests", {skip}, async () => {
  const vm = await Box.open("ubuntu", shared)
  try {
    const cancel = new AbortController()
    const reason = new Error("cancel pending tools")
    const scheduled = setTimeout(() => cancel.abort(reason), 40)
    const pending = [vm.exec("sleep 10",{signal:cancel.signal}),vm.read("x"),vm.template()]
    try {
      for (const item of await Promise.allSettled(pending)) {
        assert.equal(item.status,"rejected")
        assert.equal(item.reason, reason)
      }
    } finally { clearTimeout(scheduled) }
    assert.ok(vm.closed)
  } finally { await vm.close() }
})

test("a stopped worker wakes the client and releases the shared mapping", {skip}, async () => {
  const count = () => readFileSync("/proc/self/maps","utf8").split("memfd:bloodbox-rpc").length-1
  const initial = count()
  for (let i=0; i<3; ++i) {
    const vm = await Box.open("alpine", shared)
    try {
      assert.equal(count(), initial+1)
      const results = Promise.allSettled([vm.exec("sleep 3"),vm.read("x"),vm.exec("echo yes")])
      process.kill(vm.pid,"SIGKILL")
      for (const item of await results) assert.equal(item.status, "rejected")
    } finally { await vm.close() }
    assert.equal(count(), initial)
  }
})

test("shared channel budgets and queue limits", {skip}, async () => {
  for (const options of [{transport:"unknown"}, {transport:"pipe",spinUs:5}, {...shared,spinUs:-1},
    {...shared,burstUs:129},{...shared,spinUs:1.5},{...shared,cpus:2},{...shared,kernel:"ubuntu"}])
    await assert.rejects(Box.open("alpine",options),TypeError)
  const vm = await Box.open("alpine",shared)
  try {
    const held = [vm.exec("sleep 0.05"), ...Array.from({length:255},() => vm.call("ping"))]
    await assert.rejects(vm.call("ping"), RangeError)
    assert.ok((await Promise.all(held)).every(x=>x.ok))
    const data = Buffer.alloc(240000, 0x9f)
    await vm.write("blob", data)
    assert.deepEqual(await vm.read("blob",{binary:true}), data)
    await assert.rejects(vm.write("big","t".repeat(1<<20)),RangeError)
    assert.ok((await vm.call("ping")).ok)
  } finally { await vm.close() }
})

test("binary streams and 256 KiB commands keep exact bytes", {skip}, async () => {
  const data = Buffer.alloc(262144)
  for (let i=0; i<data.length; ++i) data[i] = (i*37+3) & 255
  for (const options of [{transport:"pipe"},shared]) {
    const vm = await Box.open("alpine", options)
    try {
      const r = await vm.execBytes("cat; printf '\\000\\377' >&2; exit 7",{stdin:data,limit:data.length})
      assert.equal(r.code,7)
      assert.deepEqual(r.stdout,data)
      assert.deepEqual(r.stderr,Buffer.from([0,255]))
      const tail = await vm.execBytes(["cat"],{stdin:data,limit:10,capture:"tail"})
      assert.ok(tail.stdout_truncated)
      assert.deepEqual(tail.stdout,data.subarray(-10))
      const text = await vm.execBytes(["cat"],{stdin:"☂"})
      assert.deepEqual(text.stdout,Buffer.from("☂"))
      const bad = await vm.execBytes(["./missing"])
      assert.equal(bad.code,127)
      assert.ok(Buffer.isBuffer(bad.stderr))
      const worker = await vm.popen(["cat"])
      try {
        const out = await worker.communicate(data)
        assert.deepEqual(out.stdout,data)
      } finally { await worker.close() }
    } finally { await vm.close() }
  }
})

test("shared batches continue after filling the reply buffer and split on request bounds", {skip}, async () => {
  const vm = await Box.open("ubuntu",shared)
  try {
    const bytes = Buffer.alloc(262144,0x93)
    await vm.write("data",bytes)
    const rows = await vm.batch(Array.from({length:34},(_,i) =>
      ({op:"read",path:"data",base64:true,limit:262144-i})))
    assert.equal(rows.length,34)
    for (let i=0;i<rows.length;i++)
      assert.deepEqual(Buffer.from(rows[i].stdout,"base64"),bytes.subarray(i))
    const large = Array.from({length:12},(_,i)=>({op:"write",path:"large",data:String(i)+"x".repeat(238000)}))
    assert.ok((await vm.batch(large)).every(r => r.ok))
    assert.equal(await vm.read("large"),large.at(-1).data)
    const requests = Array.from({length:256},(_,i) => i%2 ?
      {op:"read",path:"n"} : {op:"write",path:"n",data:String(i)})
    const values = await vm.batch(requests)
    for (let i=1;i<requests.length;i+=2) assert.equal(values[i].stdout,String(i-1))
    const next = await vm.exec("echo still-synchronized")
    assert.equal(next.stdout, "still-synchronized\n")
  } finally { await vm.close() }
})

test("a whole-system controller can use a mailbox and restore a private template",
  {skip:skip || !existsSync("build/systems/alpine.ext4") || !existsSync("build/vmlinux-system")}, async () => {
    const disk = randomUUID()
    execFileSync("./bloodbox",["volume","import",disk,"build/systems/alpine.ext4"])
    let vm
    try {
      vm = await System.open(disk, {kernel:null, transport:"shared",spinUs:64})
      await vm.expect("bb# ", {timeout_ms:30000})
      assert.equal((await vm.shell("echo hi")).stdout,"hi\n")
      const child = await vm.fork()
      try {
        assert.equal(child.transport, "shared")
        assert.equal((await child.shell("echo restored")).stdout,"restored\n")
      } finally { await child.close() }
    } finally {
      await vm?.close()
      execFileSync("./bloodbox",["volume","delete",disk])
    }
  })
