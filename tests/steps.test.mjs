import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

for (const image of ["alpine", "ubuntu"]) {
  test("mixed synchronous guest request on " + image, async () => {
    const vm = await Box.open(image)
    try {
      const data = Buffer.from([48, 0, 255, 13, 10])
      const steps = [{op:"write", path:"tag", data}, {op:"read", path:"tag", offset:1},
                     {op:"exec", argv:["cat"], stdin:data}]
      const group = await vm.runSteps(steps, {base64:true})
      assert.ok(group.ok && !group.rolled_back)
      assert.deepEqual(Buffer.from(group.results[1].stdout, "base64"), data.subarray(1))
      assert.deepEqual(Buffer.from(group.results[2].stdout, "base64"), data)
      assert.deepEqual(steps[0].data, data)
      const linux = process.platform === "linux"
      if (linux) await vm.shell("n=base")
      const first = linux ? {op:"shell",source:"n=other; printf %s \"$n\""} : {op:"exec",cmd:"printf other"}
      const r = await vm.runSteps([first,
                                   {op:"exec",cmd:"echo mutate >tag; exit 5"},
                                   {op:"read",path:"tag"}], {stop_on_error:false})
      assert.ok(!r.ok && r.rolled_back)
      if (linux) assert.ok(r.results[0].running)
      assert.deepEqual(r.results.map(v => v.stdout), ["other", "", "mutate\n"])
      assert.deepEqual(await vm.read("tag",{binary:true}), data)
      if (linux) assert.equal((await vm.shell("printf %s \"$n\"")).stdout, "base")
      await assert.rejects(vm.runSteps([{op:"exec", cmd:"exit", cwd:"a", limit:8}]))
      await assert.rejects(vm.runSteps([{op:"write", path:"a"}]))
      await assert.rejects(vm.runSteps([{op:"pause"}]))
      const invalid = await vm.runSteps([{op:"write",path:"tag",data:"bad"},{op:"read",path:".."}],{atomic:false})
      assert.ok(!invalid.ok)
      assert.deepEqual(await vm.read("tag",{binary:true}), data)
    } finally { await vm.close() }
  })
}
