import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

for (const image of ["alpine", "ubuntu"]) {
  test("interpreter state and failed steps on " + image, async () => {
    const vm = await Box.open(image, {checkpoints:true})
    try {
      assert.ok((await vm.shell("bb_var=stored")).running)
      const child = await vm.shell('printf %s "$bb_var"; bb_var=x; exit 32',
                                   {forked:true, limit:3, capture:"tail"})
      assert.deepEqual([child.ok,child.running,child.code,child.stdout], [false,true,32,"red"])
      const trial = await vm.trial('printf %s "$bb_var"; bb_var=temporary', {language:"shell"})
      assert.ok(trial.ok && trial.rewind_us >= 0)
      assert.equal(trial.stdout, "stored")
      const r = await vm.runSteps([{op:"shell",source:'printf %s "$bb_var"; bb_var=changed'},
                                   {op:"cell_close"}, {op:"exec",cmd:"exit 8"}])
      assert.ok(!r.ok && r.rolled_back && r.results[0].running)
      assert.equal(r.results[0].stdout, "stored")
      const replies = await vm.batch([{op:"shell",source:'echo "$bb_var"'},
                                      {op:"shell",source:"return 19"}])
      assert.equal(replies[0].stdout, "stored\n")
      assert.ok(!replies[1].ok)
      await vm.cellClose()
      assert.equal((await vm.shell('printf %s "$bb_var"')).stdout, "")
    } finally { await vm.close() }
  })
}
