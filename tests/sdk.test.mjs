import { strict as assert } from "node:assert"
import { test } from "node:test"
import { existsSync } from "node:fs"
import { Box, ToolError } from "../sdk/bloodbox.mjs"

for (const image of ["alpine", "ubuntu"]) {
  test(image + " agent work on Linux KVM", async () => {
    const vm = await Box.open(image)
    try {
      assert.equal((await vm.info()).state, "ready")
      const r = await vm.exec(["sh", "-c", 'printf %s "$Y"; cat'], {
        env: {Y: "🚀"}, stdin: new Uint8Array([0,1,255]), base64: true
      })
      assert.equal(r.code, 0)
      assert.deepEqual(Buffer.from(r.stdout, "base64"), Buffer.from([240,159,154,128,0,1,255]))
      await vm.write("code", "a - b")
      const bytes = Buffer.alloc(256 << 10, 0xab)
      await vm.write("raw", bytes)
      assert.deepEqual(await vm.read("raw", {binary:true}), bytes)
      await vm.write("__proto__", "special")
      const files = await vm.readMany(["code","__proto__"])
      assert.equal(files.__proto__, "special")
      assert.equal(files.code, "a - b")
      await assert.rejects(vm.read("raw",{limit:1}), RangeError)
      await assert.rejects(vm.read("missing"), ToolError)
      assert.equal((await vm.find("co*")).entries[0].path, "code")
      assert.equal((await vm.search("a - b")).entries[0].column, 1)
      const changes = [{path:"code",old:"-",data:"+"}]
      const bad = await vm.patch(changes,{check:"echo error >&2; exit 4"})
      assert.equal(bad.patch.committed, false)
      assert.equal(await vm.read("code"), "a - b")
      await vm.mark()
      assert.equal((await vm.patch(changes)).patch.committed, true)
      assert.equal(await vm.read("code"), "a + b")
      const child = await vm.fork()
      try {
        await child.edit("code", "a", "child")
        assert.equal(await child.read("code"), "child + b")
        await vm.rewind()
        await vm.unmark()
        assert.equal(await vm.read("code"), "a - b")
      } finally { await child.close() }
      const outputs = await vm.batch(Array.from({ length: 60 }, (_,i) =>
        ({ op: "exec", cmd: "printf " + i })))
      assert.deepEqual(outputs.map(x=>x.stdout),Array.from({ length: 60 },(_,i)=>String(i)))
      await assert.rejects(vm.batch([{op:"write",path:"dirty",data:"1"},{op:"stop"}]))
      assert.equal((await vm.call("read",{path:"dirty"})).ok, false)
      await assert.rejects(vm.call("ping",{op:"stop"}))
      await assert.rejects(vm.write("big","x".repeat(1 << 20)),RangeError)
      const results = await Promise.all(Array.from({length:10}, () => vm.read("raw",{binary:true})))
      assert.ok(results.every(v=>v.equals(bytes)))
      assert.equal((await vm.exec("sleep 10",{timeout_ms:75})).timed_out, true)
      assert.equal((await vm.exec("echo 12345",{capture:"tail",limit:2})).stdout, "5\n")
    } finally { await vm.close() }
    await assert.rejects(vm.info())
  })
}

test("aborting an in-flight call stops just that session", async () => {
  const vm = await Box.open()
  const controller = new AbortController()
  const first = vm.exec("sleep 20", {signal: controller.signal})
  const second = vm.exec("printf late")
  const results = Promise.allSettled([first,second])
  setTimeout(() => controller.abort(new Error("cancelled")),50)
  for (const result of await results) {
    assert.equal(result.status, "rejected")
    assert.equal(result.reason.message, "cancelled")
  }
  await vm.close()
  assert.throws(() => process.kill(vm.pid, 0))
})

test("live interpreter snapshots from JavaScript", async context => {
  const { existsSync } = await import("node:fs")
  if (!existsSync(new URL("../build/node.sqfs",import.meta.url))) {
    context.skip("run make dev-images")
    return
  }
  const vm = await Box.open("node", {memory:256})
  try {
    assert.equal((await vm.javascript("const values = [1]")).running, true)
    await vm.mark()
    assert.equal((await vm.javascript("values.push(2); console.log(values.join())")).stdout, "1,2\n")
    await vm.rewind()
    await vm.unmark()
    assert.equal((await vm.javascript("console.log(values.join())")).stdout, "1\n")
    assert.equal((await vm.cellClose()).running, false)
  } finally { await vm.close() }
})

test("job slots keep their logs through a VM rewind", async () => {
  const vm = await Box.open()
  try {
    const job = await vm.startJob(["sh","-c","echo service; exec sleep 30"], {slot: 3})
    assert.equal((await job.poll({wait_ms: 100})).stdout, "service\n")
    await vm.mark()
    assert.equal((await job.stop()).running,false)
    await vm.rewind()
    await vm.unmark()
    const previous = vm.job(3)
    assert.equal((await previous.poll()).running,true)
    assert.equal((await previous.stop()).code,137)
    await assert.rejects(vm.waitPort(49999,{timeout_ms:30}),ToolError)
    assert.equal((await vm.tcp(49999,"hello",{timeout_ms:30})).timed_out,true)
  } finally { await vm.close() }
})

if (process.platform === "linux" && existsSync(new URL("../build/kernels/ubuntu/initrd", import.meta.url))) {
  test("stock kernel, direct I/O and branch configuration", async () => {
    const vm = await Box.open("alpine", {kernel:"ubuntu", memory:384, cpus:2, sparseRam:true})
    try {
      const info = await vm.info()
      assert.equal(info.kernel, "ubuntu")
      assert.ok(info.sparse_mib > 0)
      assert.equal(info.balloon.reporting, true)
      assert.equal((await vm.balloon(8, {wait_ms:10000})).actual_pages, 2048)
      assert.ok((await vm.trim()).discarded_zero_kib >= 0)
      const binary = Buffer.alloc(123451, 0x6a)
      await vm.write("file", binary)
      const child = await vm.fork()
      try {
        assert.equal((await child.info()).kernel, "ubuntu")
        assert.equal((await child.info()).balloon.actual_pages, 2048)
        assert.equal((await child.balloon(0, {wait_ms:10000})).actual_pages, 0)
        assert.deepEqual(await child.read("file", {binary:true}), binary)
        await child.write("file", "new")
        await child.rewind()
        assert.equal((await child.info()).balloon.actual_pages, 2048)
        assert.deepEqual(await child.read("file", {binary:true}), binary)
      } finally { await child.close() }
    } finally { await vm.close() }
  })
}

if (process.platform === "linux") {
  test("shell cells preserve bindings across calls and a rollback", async () => {
    const vm = await Box.open("ubuntu")
    try {
      assert.equal((await vm.shell("export NAME=bloodbox")).running, true)
      const disposable = await vm.shell('printf "%s" "$NAME"; NAME=other; exit 89', {forked:true})
      assert.deepEqual([disposable.code, disposable.running, disposable.stdout], [89,true,"bloodbox"])
      await vm.mark()
      await vm.shell("NAME=changed")
      await vm.rewind()
      assert.equal((await vm.shell('printf "%s" "$NAME"')).stdout, "bloodbox")
      assert.equal((await vm.shell("return 74")).code, 74)
      assert.equal((await vm.cellClose()).running, false)
    } finally { await vm.close() }
  })
}

if (process.platform === "linux") {
  test("workspace changes, service status and pause at the guest boundary", async () => {
    const vm = await Box.open()
    try {
      assert.deepEqual((await vm.changes()).entries, [])
      await vm.write("data","bytes")
      await vm.exec("ln -s ./data link")
      assert.equal((await vm.changes("d*")).entries[0].change,"added")
      assert.equal(await vm.readlink("link"), "./data")
      await assert.rejects(vm.original("data"), ToolError)
      const svc = await vm.startJob("sleep 60", {slot:4})
      assert.equal((await svc.pause()).paused,true)
      assert.equal((await vm.jobs())[0].paused,true)
      assert.equal((await svc.resume()).paused,false)
      await assert.rejects(svc.wait({timeout_ms:20}), {name:"TimeoutError"})
      assert.equal((await svc.stop()).code,137)
      const next = await vm.startJob("echo reused; exit 9", {slot:4})
      assert.equal((await next.wait()).stdout,"reused\n")
      assert.equal((await vm.jobs())[0].code,9)
      await next.stop()
      assert.deepEqual(await vm.jobs(),[])
    } finally { await vm.close() }
  })
}

if (process.platform === "linux") {
  test("native command and shell trials preserve the caller's state", async () => {
    const vm = await Box.open()
    try {
      await vm.shell("n=50")
      await vm.mark()
      const r = await vm.trial("n=99; echo $n; touch test; return 42", {language:"shell"})
      assert.equal(r.code,42)
      assert.equal(r.stdout,"99\n")
      assert.ok(r.rewind_us > 0)
      assert.equal((await vm.shell("echo $n")).stdout,"50\n")
      const cmd = await vm.trial(["sh","-c","test ! -f test && cat"],{stdin:"good"})
      assert.equal(cmd.stdout,"good")
      await vm.unmark()
    } finally { await vm.close() }
  })
}
