import { strict as assert } from "node:assert"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

test("interactive PTY survives a mark and fork", async () => {
  const vm = await Box.open("alpine", {checkpoints:true})
  const send = async (target, line) => {
    let r = await target.termIO(line+"\n", {wait_ms:100})
    assert.equal(r.input_bytes,line.length+1)
    let out = r.stdout
    for (let i=0;i<20 && r.running;i++) {
      r = await target.termIO("", {wait_ms:100})
      out += r.stdout
    }
    assert.equal(r.running,false)
    assert.equal(out,line)
  }
  try {
    let r = await vm.termOpen('stty -echo; printf READY; read -r line; printf %s "$line"',
                              {rows:22,cols:130,wait_ms:100})
    let out = r.stdout
    for (let i=0;i<20 && out!=="READY";i++) out += (await vm.termIO("", {wait_ms:100})).stdout
    assert.equal(out,"READY")
    assert.equal((await vm.info()).state,"terminal")
    await vm.mark()
    const child = await vm.fork()
    try { await send(child,"branch") } finally { await child.close() }
    await send(vm,"parent")
    await vm.rewind()
    await vm.unmark()
    await send(vm,"recovered")
    await vm.termOpen("sleep 3", {wait_ms:1})
    await vm.termClose()
  } finally { await vm.close() }
})
