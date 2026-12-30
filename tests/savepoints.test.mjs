import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box, ToolError } from "../sdk/bloodbox.mjs"

test("savepoints nest inside a mark and contain atomic batches", async () => {
  for (const image of ["alpine", "ubuntu"]) {
    const vm = await Box.open(image, {checkpoints:true})
    try {
      await vm.write("x", "base")
      await vm.mark()
      const [edit] = await vm.batch([{op:"write", path:"x", data:"mark"}], {atomic:true})
      assert.equal(edit.ok, true)
      const outer = await vm.createSavepoint()
      await vm.write("x", "outer")
      const inner = await vm.createSavepoint()
      assert.equal((await vm.info()).savepoint_depth, 2)
      await vm.write("x", "inner")
      await assert.rejects(vm.rollback(outer), ToolError)
      await assert.rejects(vm.unmark(), ToolError)
      const rows = await vm.batch([{op:"write", path:"x", data:"bad"}, {op:"exec", cmd:"exit 2"}], {atomic:true})
      assert.equal(rows[1].code, 2)
      assert.equal(await vm.read("x"), "inner")
      assert.equal((await vm.release(inner)).savepoint_depth, 1)
      assert.equal(await vm.read("x"), "inner")
      await assert.rejects(vm.release(inner), ToolError)
      const r = await vm.rollback(outer)
      assert.deepEqual([r.ticket,r.savepoint_depth], [outer,0])
      assert.ok(r.rewind_us >= 0)
      assert.equal(await vm.read("x"), "mark")
      await vm.rewind()
      assert.equal(await vm.read("x"), "base")
      await vm.unmark()
    } finally { await vm.close() }
  }
})

test("pipelined savepoints are unique, bounded, and reversible in order", async () => {
  const vm = await Box.open("alpine", {checkpoints:true})
  try {
    await vm.write("n","0")
    const points = await Promise.all(Array.from({length:16}, async (_,i) => {
      const pending = vm.createSavepoint()
      await vm.write("n",String(i+1))
      return pending
    }))
    assert.equal(new Set(points).size,16)
    await assert.rejects(vm.createSavepoint(), ToolError)
    for (const value of [0, -1, 0.1, true, "7", null, 2**31]) {
      await assert.rejects(vm.release(value), TypeError)
      await assert.rejects(vm.rollback(value), TypeError)
    }
    assert.equal(await vm.read("n"),"16")
    for (let i=15; i>=0; i--) {
      assert.equal((await vm.rollback(points[i])).savepoint_depth,i)
      assert.equal(await vm.read("n"),String(i))
    }
  } finally { await vm.close() }
})
