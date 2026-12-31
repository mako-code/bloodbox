import { strict as assert } from "node:assert"
import { readdirSync, unlinkSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

const state = fileURLToPath(new URL("../state/", import.meta.url))
const clean = () => {
  for (const name of readdirSync(state)) if (name.startsWith(".step.")) unlinkSync(state + name)
}

test("remembered results", {skip:process.platform !== "linux"}, async t => {
  clean()
  t.after(clean)
  const run = async transport => {
    const vm = await Box.open("alpine", {memory:80, remember:1024, transport})
    try {
      await vm.write("input", "a")
      const first = await vm.exec("sleep 1.1; head -c 16 /dev/urandom | sha256sum | tee result", {remember:true})
      assert.ok(first.ok)
      assert.equal(await vm.read("result"), first.stdout)
      const quick = await vm.exec("cat", {stdin:new Uint8Array(2), remember:true, base64:true})
      assert.deepEqual([quick.stdout, quick.remembered], ["AAA=", false])
      const seed = await vm.template()
      const child = await seed.branch()
      try { assert.equal(await child.read("result"), first.stdout) }
      finally { await child.close(); await seed.close() }
      return first
    } finally { await vm.close() }
  }
  const first = await run("shared"), second = await run("pipe")
  assert.deepEqual([first.remembered, second.remembered], [false, true])
  assert.equal(first.stdout, second.stdout)
  for (const options of [{remember:0.5}, {remember:"yes"}, {remember:true, snapshot:"x"}])
    await assert.rejects(Box.open("alpine", options), TypeError)
})
