import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

test("native trials return command status after rollback", async () => {
  for (const image of ["alpine", "ubuntu"]) {
    const vm = await Box.open(image, {checkpoints:true})
    try {
      await vm.write("tag", "initial")
      await vm.mark()
      await vm.write("tag", "current")
      for (const code of [0, 3]) {
        const out = await vm.trial("cat tag; echo changed >tag; exit " + code)
        assert.deepEqual([out.ok, out.code, out.stdout], [code === 0, code, "current"])
        assert.ok(out.rewind_us >= 0)
        assert.equal(await vm.read("tag"), "current")
      }
      const data = Buffer.from([255, 0, 3, 10, 4])
      const out = await vm.trial(["cat"], {stdin:data, base64:true, limit:3, capture:"tail"})
      assert.deepEqual(Buffer.from(out.stdout, "base64"), data.subarray(-3))
      const timeout = await vm.trial("rm tag; sleep 6", {timeout_ms:100})
      assert.ok(timeout.timed_out && !timeout.ok && timeout.rewind_us >= 0)
      assert.equal(await vm.read("tag"), "current")
      await vm.rewind()
      assert.equal(await vm.read("tag"), "initial")
    } finally { await vm.close() }
  }
})

test("single capture preserves byte limits across queued and batched calls", async () => {
  for (const image of ["alpine","ubuntu"]) {
    const vm = await Box.open(image)
    try {
      const data = Buffer.alloc(32768)
      for (let i=0; i<data.length; ++i) data[i] = i & 255
      const [batch, r, rejected] = await Promise.all([
        vm.batch([{op:"write",path:"x",data:"ABCDEFGHIJ"},
                  {op:"exec",cmd:"cat x",limit:4,capture:"tail"}]),
        vm.exec(["cat"],{stdin:data,base64:true,limit:7,capture:"head_tail"}),
        vm.exec("rm x",{capture:"bad"}),
      ])
      assert.equal(batch[1].stdout, "GHIJ")
      assert.equal(r.stdout_bytes, 7)
      assert.equal(r.stdout_total_bytes, data.length)
      assert.equal(r.stdout_split, 3)
      assert.deepEqual(Buffer.from(r.stdout,"base64"), Buffer.concat([data.subarray(0,3),data.subarray(-4)]))
      assert.equal(rejected.ok, false)
      assert.equal(await vm.read("x"), "ABCDEFGHIJ")
    } finally { await vm.close() }
  }
})

test("ordered commands with binary stdin, separate processes and full rollback", async () => {
  const vm = await Box.open()
  try {
    const data = Buffer.from([255,0,1,7])
    await vm.write("x", "base")
    const r = await vm.execMany(["mkdir new", {argv:["cat"], stdin:data, cwd:"new"},
      {cmd:'printf %s "$Y" >x; cat x; exit 4',env:{Y:"updated"}}, "touch late"], {base64:true})
    assert.equal(r.code, 4)
    assert.equal(r.rolled_back, true)
    assert.deepEqual(r.results.map(v => v.code), [0,0,4])
    assert.deepEqual(Buffer.from(r.results[1].stdout, "base64"), data)
    assert.equal(Buffer.from(r.results[2].stdout, "base64").toString(), "updated")
    assert.equal(await vm.read("x"), "base")
    await vm.checked("exec", {cmd:"test ! -e new && test ! -e late"})
    const after = await vm.execMany([["false"],"echo hi >x","cat x"], {atomic:false,stop_on_error:false})
    assert.equal(after.rolled_back, false)
    assert.equal(after.results[2].stdout, await vm.read("x"))
    await assert.rejects(vm.execMany([{argv:"true"}]), TypeError)
    await assert.rejects(vm.execMany([]), TypeError)
  } finally { await vm.close() }
})

for (const image of ["alpine", "ubuntu"]) {
  test(image + " atomic groups can roll back inside a checkpoint", async () => {
    const vm = await Box.open(image, {checkpoints:true})
    try {
      await vm.write("tag", "initial")
      await vm.mark()
      const change = await vm.execMany(["printf after >tag", "printf 0123456789"],
        {limit:4, capture:"head_tail"})
      assert.ok(change.ok)
      assert.equal(change.results[1].stdout, "0189")
      assert.equal(change.results[1].stdout_total_bytes, 10)
      assert.equal(change.results[1].stdout_split, 2)
      const preview = await vm.execMany(["rm tag", "printf 0123456789"],
        {dry_run:true, limit:3, capture:"tail"})
      assert.ok(preview.ok && preview.rolled_back)
      assert.equal(preview.results[1].stdout, "789")
      const timed = await vm.execMany(["rm tag", "sleep 3"], {timeout_ms:150})
      assert.ok(timed.timed_out && timed.rolled_back)
      assert.equal(timed.code, 124)
      assert.equal(await vm.read("tag"), "after")
      await vm.rewind()
      await vm.unmark()
      assert.equal(await vm.read("tag"), "initial")
    } finally { await vm.close() }
  })
}

test("Linux-only options are refused on macOS", {skip:process.platform !== "darwin"}, async () => {
  const vm = await Box.open("alpine")
  try {
    await assert.rejects(async () => vm.exec("true", {remember:true}), /remember requires the Linux backend/)
    assert.equal((await vm.exec("echo alive")).stdout, "alive\n")
  } finally { await vm.close() }
})
