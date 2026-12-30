import {strict as assert} from "node:assert"
import {test} from "node:test"
import {Box,ToolError} from "../sdk/bloodbox.mjs"

test("native job waves and rollback keep slot ownership",async t => {
  const vm = await Box.open("alpine",{checkpoints:true})
  try {
    if (process.platform === "darwin" && (await vm.info()).background_jobs !== true) {
      await assert.rejects(vm.parallel(["touch absent"]), /background jobs/)
      await vm.checked("exec",{cmd:"test ! -e absent"})
      t.skip("update the guest for background jobs")
      return
    }
    const job = await vm.startJob("while [ ! -e go ]; do sleep .01; done; cat go",{slot:2})
    try {
      await job.pause()
      assert.equal((await vm.jobs())[0].paused,true)
      const ticket = await vm.createSavepoint()
      await vm.write("go","child")
      await job.resume()
      assert.equal((await job.wait()).stdout,"child")
      await vm.rollback(ticket)
      await assert.rejects(vm.parallel(["sleep 10","true"],{concurrency:2}),ToolError)
      assert.deepEqual((await vm.jobs()).map(r => r.slot),[2])
      await vm.advance(10)
      assert.equal((await vm.jobs())[0].paused,true)
      await vm.write("go","parent")
      await job.resume()
      assert.equal((await job.wait()).stdout,"parent")
    } finally { await job.stop() }
    const rows = await vm.parallel(["echo one",["echo","two"],"exit 23"],{concurrency:2})
    assert.deepEqual(rows.map(r => [r.stdout,r.code]),[["one\n",0],["two\n",0],["",23]])
    assert.deepEqual(rows.map(r => r.ok),[true,true,false])
    const failed = await vm.startJob("exit 37")
    assert.equal((await failed.wait()).ok,false)
    assert.equal((await failed.stop()).ok,false)
    const killed = await vm.startJob("sleep 60")
    const result = await killed.stop()
    assert.deepEqual([result.ok,result.code],[true,137])
    assert.deepEqual(await vm.jobs(),[])
  } finally { await vm.close() }
})
