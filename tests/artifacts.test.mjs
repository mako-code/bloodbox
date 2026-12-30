import {strict as assert} from "node:assert"
import {execFileSync} from "node:child_process"
import {randomBytes, randomUUID, createHash} from "node:crypto"
import {existsSync, readlinkSync, readdirSync} from "node:fs"
import {test} from "node:test"
import {Box, System, Artifact, ToolError} from "../sdk/bloodbox.mjs"

const skip = process.platform !== "linux" ||
  !existsSync(new URL("../build/bbtemplates.node",import.meta.url))
const digest = data => createHash("sha256").update(data).digest("hex")
function descriptors() {
  return readdirSync("/proc/self/fd").flatMap(n => {
    try {
      const link = readlinkSync("/proc/self/fd/"+n)
      return /memfd:bloodbox-(?:template|input)/.test(link) ? [link] : []
    } catch { return [] }
  }).sort()
}

for (const transport of ["pipe","shared"]) {
  test(transport+" transfers exact binary boundaries and persistent artifacts",
       {skip,timeout:60000},async () => {
    const before = descriptors()
    const vm = await Box.open("alpine",{transport,memory:192})
    let file, copy
    try {
      for (const n of [0,1,262143,262144,262145,524288,(2<<20)+1]) {
        const view = randomBytes(n+19).subarray(11,11+n)
        const expected = Buffer.from(view)
        const sent = vm.put("x",view)
        view.fill(255)
        assert.equal((await sent).size_bytes,n)
        assert.deepEqual(await vm.get("x",{max_bytes:Math.max(n,1)}),expected)
      }
      const payload = randomBytes((8<<20)+31)
      await vm.put("x",payload)
      file = await vm.openArtifact("x")
      assert.ok(file instanceof Artifact)
      assert.equal(file.size,payload.length)
      await vm.put("x","other")
      await vm.close()
      assert.equal(file.closed,false)
      const h = createHash("sha256")
      for await (const chunk of file.chunks({chunkSize:257003})) h.update(chunk)
      assert.equal(h.digest("hex"),digest(payload))
      assert.deepEqual(await file.read({offset:payload.length}),Buffer.alloc(0))
      assert.deepEqual(await file.read({offset:9,length:11}),payload.subarray(9,20))
      await assert.rejects(file.read({offset:-1}),RangeError)
      await assert.rejects(file.read({length:file.size+1}),RangeError)
      await assert.rejects(file.chunks({chunkSize:0}).next(),RangeError)
      copy = await Box.open("ubuntu",{memory:192,transport})
      await assert.rejects(copy.put("other",file,{max_bytes:4}),RangeError)
      const read = file.read()
      const writes = [copy.put("saved",file),copy.put("again",file)]
      file.close()
      file.close()
      assert.ok(file.closed)
      await assert.rejects(file.read(),/closed/)
      await assert.rejects(copy.put("closed",file),/closed/)
      assert.equal(digest(await read),digest(payload))
      await Promise.all(writes)
      for (const name of ["saved","again"]) assert.equal(digest(await copy.get(name)),digest(payload))
    } finally { file?.close(); await vm.close(); await copy?.close() }
    assert.deepEqual(descriptors(),before)
  })

  test(transport+" transfer ordering, cancelled requests, guest errors and seals",
       {skip,timeout:60000},async () => {
    const before = descriptors()
    const vm = await Box.open("alpine",{transport,memory:128})
    let seed, child, file
    try {
      await vm.put("x","über\n")
      await assert.rejects(vm.put("x","é",{max_bytes:1}),RangeError)
      await assert.rejects(vm.put("x",{}),TypeError)
      for (const key of ["", "abc\0d", "q".repeat(4096), "\ud800"])
        await assert.rejects(vm.put(key,"x"),TypeError)
      for (const max_bytes of [0,-1,false,1.5,(1<<30)+1])
        await assert.rejects(vm.get("x",{max_bytes}),RangeError)
      await assert.rejects(vm.get("x",{max_bytes:5}),ToolError)
      await assert.rejects(vm.put("../bad","abc"),ToolError)
      await assert.rejects(vm.get("absent"),ToolError)
      await vm.pause()
      await assert.rejects(vm.put("x","blocked"),ToolError)
      await assert.rejects(vm.openArtifact("x"),ToolError)
      await vm.resume()
      assert.equal((await vm.get("x")).toString(),"über\n")
      const controller = new AbortController()
      const pending = vm.put("x","blocked",{signal:controller.signal})
      controller.abort(new Error("stop before dispatch"))
      await assert.rejects(pending,/stop before dispatch/)
      await assert.rejects(vm.get("x",{signal:controller.signal}),/stop before dispatch/)
      const payload = randomBytes(900001)
      const first = vm.put("x",payload)
      const captured = vm.template()
      const download = vm.openArtifact("x")
      const second = vm.write("x","done")
      ;[,seed,file] = await Promise.all([first,captured,download,second])
      assert.equal(await vm.read("x"),"done")
      assert.deepEqual(await file.read(),payload)
      child = await seed.branch()
      assert.deepEqual(await child.get("x"),payload)
      const ticket = await child.createSavepoint()
      await child.put("x","local")
      await child.rollback(ticket)
      assert.deepEqual(await child.get("x"),payload)
      await assert.rejects(file.read({signal:controller.signal}),/stop before dispatch/)
    } finally { file?.close(); await child?.close(); seed?.close(); await vm.close() }
    assert.deepEqual(descriptors(),before)
  })
}

test("after a session ends only the exported artifact survives",{skip},async () => {
  const owner = await Box.open()
  let seed, pool, file
  try {
    await owner.put("x","base")
    seed = await owner.template()
    pool = await seed.sessions()
    const held = await pool.acquire()
    await held.vm.put("x","changed")
    const exporting = held.vm.openArtifact("x")
    await held.close()
    file = await exporting
    await assert.rejects(held.vm.get("x"),/checkout has ended/)
    await assert.rejects(held.vm.put("x",file),/checkout has ended/)
    await pool.run(async vm => {
      assert.equal((await vm.get("x")).toString(),"base")
      await vm.put("copy",file)
      assert.equal(await vm.read("copy"),"changed")
    })
    await pool.close()
    const chunks = []
    for await (const data of file) chunks.push(data)
    assert.equal(Buffer.concat(chunks).toString(),"changed")
  } finally { file?.close(); await pool?.close(); seed?.close(); await owner.close() }
})

test("the full-system agent accepts bulk files and rejects disconnected transfers",
     {skip:skip || !existsSync("build/systems/alpine.ext4"),timeout:60000},async () => {
  const disk = randomUUID()
  execFileSync("./bloodbox",["volume","import",disk,"build/systems/alpine.ext4"])
  try {
    const vm = await System.open(disk,{kernel:null,port:"agent",memory:192})
    try {
      await assert.rejects(vm.get("x"),ToolError)
      await vm.waitAgent()
      const data = randomBytes(700011)
      await vm.put("x",data)
      assert.deepEqual(await vm.get("x"),data)
    } finally { await vm.close() }
  } finally { execFileSync("./bloodbox",["volume","delete",disk]) }
})
