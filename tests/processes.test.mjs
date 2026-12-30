import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box, ToolError, ProcessLimit, ProcessTimeout, ProcessPaused } from "../sdk/bloodbox.mjs"

const linux = process.platform === "linux"

test("stdout line reads leave the next packet inside the checkpoint", {skip:!linux}, async () => {
  const vm = await Box.open()
  try {
    const p = await vm.popen("printf 'first\\r\\nsecond\\nlast'; cat")
    assert.equal((await p.io("", {readline:true, wait_ms:1000})).stdout.toString(), "first\r\n")
    const child = await vm.fork()
    try {
      for (const handle of [p, child.attachProcess(p.id)]) {
        assert.equal((await handle.io("", {readline:true, wait_ms:1000})).stdout.toString(), "second\n")
        const out = await handle.communicate("!")
        assert.equal(out.stdout.toString(), "last!")
        assert.equal(out.code, 0)
        await handle.close()
      }
    } finally { await child.close() }
  } finally { await vm.close() }
})

test("separate binary pipes, backpressure, output cap and exit status", {skip:!linux}, async () => {
  const vm = await Box.open()
  try {
    const p = await vm.popen("printf begin >&2; cat; printf end >&2; exit 31")
    const bytes = Buffer.alloc(3*1024*1024 + 179)
    for (let i=0; i<bytes.length; i++) bytes[i] = i%256
    let partial
    try {
      await p.communicate(bytes, {max_bytes:100003,timeout_ms:30000})
      assert.fail("Expected ProcessLimit")
    } catch (e) {
      assert.ok(e instanceof ProcessLimit)
      partial = e.partial
    }
    assert.equal(partial.stdout.length+partial.stderr.length,100003)
    assert.equal(partial.outputPending,true)
    const rest = await p.communicate(bytes.subarray(partial.accepted), {max_bytes:bytes.length+8-100003, timeout_ms:30000})
    assert.equal(rest.done,true)
    assert.equal(rest.code,31)
    assert.equal(rest.accepted + partial.accepted,bytes.length)
    assert.ok(Buffer.concat([partial.stdout,rest.stdout]).equals(bytes))
    assert.equal(Buffer.concat([partial.stderr,rest.stderr]).toString(),"beginend")
    assert.equal((await vm.processes())[0].stdout_bytes,bytes.length)
    await p.close()
    await p.close()
    assert.deepEqual(await vm.processes(),[])
    await assert.rejects(() => p.io(), ToolError)
  } finally { await vm.close() }
})

test("a paused process inherits unread data, marks, forks and independent signals", {skip:!linux}, async () => {
  const vm = await Box.open()
  try {
    const p = await vm.popen(["cat"], {slot:3})
    assert.equal(p.slot,3)
    const part = await p.io("before", {wait_ms:5000,limit:2})
    assert.equal(part.stdout.toString(),"be")
    assert.ok((await p.pause()).paused)
    await vm.mark()
    await assert.rejects(() => p.communicate(), ProcessPaused)
    await p.kill()
    assert.equal((await p.communicate()).code,137)
    await p.close()
    await vm.rewind()
    await vm.unmark()
    const child = await vm.fork()
    try {
      const other = child.attachProcess(p.id)
      await other.resume()
      const a = await other.communicate(" branch")
      assert.equal(a.stdout.toString(),"fore branch")
      await other.close()
    } finally { await child.close() }
    await p.resume()
    const [done, status] = await Promise.all([p.communicate(" parent"),vm.processes()])
    assert.equal(done.stdout.toString(),"fore parent")
    assert.equal(status[0].running,false)
    await p.close()
    const sleeper = await vm.popen("printf ready; sleep 40")
    await assert.rejects(() => sleeper.communicate("", {timeout_ms:200}), e => {
      assert.ok(e instanceof ProcessTimeout)
      assert.equal(e.partial.stdout.toString(),"ready")
      return true
    })
    await sleeper.kill()
    await sleeper.close()
  } finally { await vm.close() }
})
