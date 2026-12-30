import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

test("a mixed trial rolls back to the caller's current state", async () => {
  const vm = await Box.open("alpine", {checkpoints:true})
  try {
    await vm.write("result","outer")
    await vm.mark()
    await vm.write("result","current")
    const steps = [{op:"write", path:"result", data:"trial"}, {op:"read", path:"result"}]
    for (const fail of [false,true]) {
      const request = fail ? [...steps,{op:"exec",cmd:"exit 8"}] : steps
      const r = await vm.trial(request, {language:"steps"})
      assert.equal(r.ok, !fail)
      assert.equal(r.rolled_back, true)
      assert.ok(r.rewind_us >= 0)
      assert.equal(r.results[1].stdout, "trial")
      assert.equal(await vm.read("result"),"current")
    }
    assert.throws(() => vm.trial(steps,{language:"steps",atomic:false}), /Unsupported/)
    await vm.rewind()
    assert.equal(await vm.read("result"),"outer")
  } finally { await vm.close() }
})
