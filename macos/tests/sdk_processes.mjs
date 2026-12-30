// Live processes through the shared Node.js client, which lies next to macos/: node --test tests/sdk_processes.mjs
import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box, ToolError, ProcessLimit, ProcessTimeout, ProcessPaused } from "../../sdk/bloodbox.mjs"

for (const image of ["alpine", "ubuntu"]) for (const cpus of [1, 4]) {
  const on = (name, options, run) => test(`${name} (${image}, ${cpus} vCPU)`, async () => {
    const vm = await Box.open(image, { cpus, ...options })
    try { await run(vm) } finally { await vm.close() }
  })

  on("lines stay in the guest until asked for", { checkpoints: true }, async vm => {
    const p = await vm.popen("printf 'first\\r\\nsecond\\nlast'; touch ready; cat")
    await vm.checked("exec", { cmd: "until test -e ready; do sleep 0.01; done" })
    assert.equal((await p.io("", { readline: true, wait_ms: 1000 })).stdout.toString(), "first\r\n")
    await vm.mark()
    for (const end of ["!", "?"]) {
      assert.equal((await p.io("", { readline: true, wait_ms: 1000 })).stdout.toString(), "second\n")
      const out = await p.communicate(end)
      assert.deepEqual([out.stdout.toString(), out.code], ["last" + end, 0])
      await p.close()
      await vm.rewind()
    }
  })

  on("binary pipes, backpressure, output limit, exit status", {}, async vm => {
    const p = await vm.popen("printf begin >&2; cat; printf end >&2; exit 31")
    const bytes = Buffer.alloc(3 * 1024 * 1024 + 179, Uint8Array.from({ length: 256 }, (_, i) => i))
    let part
    await assert.rejects(() => p.communicate(bytes, { max_bytes: 100003, timeout_ms: 30000 }), e => { part = e.partial; return e instanceof ProcessLimit })
    assert.deepEqual([part.stdout.length + part.stderr.length, part.outputPending], [100003, true])
    const rest = await p.communicate(bytes.subarray(part.accepted), { max_bytes: bytes.length + 8 - 100003, timeout_ms: 30000 })
    assert.deepEqual([rest.done, rest.code, rest.accepted + part.accepted], [true, 31, bytes.length])
    assert.ok(Buffer.concat([part.stdout, rest.stdout]).equals(bytes))
    assert.equal(Buffer.concat([part.stderr, rest.stderr]).toString(), "beginend")
    assert.equal((await vm.processes())[0].stdout_bytes, bytes.length)
    await p.close(); await p.close()
    assert.deepEqual(await vm.processes(), [])
    await assert.rejects(() => p.io(), ToolError)
    await assert.rejects(() => vm.popen(["/not/here"]), ToolError)
  })

  on("pause, rewind, unrelated failures and signals", { checkpoints: true }, async vm => {
    const p = await vm.popen(["cat"], { slot: 3 })
    assert.equal(p.slot, 3)
    assert.equal((await p.io("before", { wait_ms: 5000, limit: 2 })).stdout.toString(), "be")
    assert.ok((await p.pause()).paused)
    await vm.mark()
    await assert.rejects(() => p.communicate(), ProcessPaused)
    await p.kill()
    assert.equal((await p.communicate()).code, 137)
    await p.close()
    await vm.rewind()
    assert.equal((await vm.exec("sleep 60 & exit 4")).code, 4)
    assert.equal((await vm.exec("sleep 60", { timeout_ms: 100 })).timed_out, true)
    await p.resume()
    const [done, status] = await Promise.all([p.communicate(" after"), vm.processes()])
    assert.deepEqual([done.stdout.toString(), status[0].running], ["fore after", false])
    await p.close()
    const sleeper = await vm.popen("printf ready; sleep 40")
    await assert.rejects(() => sleeper.communicate("", { timeout_ms: 200 }), e => e instanceof ProcessTimeout && e.partial.stdout.toString() === "ready")
    await sleeper.kill(); await sleeper.close()
  })
}
