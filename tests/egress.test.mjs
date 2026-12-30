import test from "node:test"
import assert from "node:assert/strict"
import http from "node:http"
import { existsSync } from "node:fs"
import { Box } from "../sdk/bloodbox.mjs"

const ready = process.platform === "linux" && existsSync(new URL("../build/node.sqfs", import.meta.url))

test("allowlisted network access", {skip:!ready, timeout:60000}, async () => {
  const server = http.createServer((request, response) => response.end("hello " + request.headers.host))
  await new Promise(done => server.listen(0, "127.0.0.1", done))
  const host = `localhost:${server.address().port}`
  const code = `(async () => {
    for (const url of ["http://${host}/", "http://example.com/"]) {
      try {
        const r = await fetch(url)
        console.log(r.status, (await r.text()).trim())
      } catch (error) { console.log(/\\(403\\)/.test(String(error.cause?.cause ?? error.cause)) ? "refused" : error) }
    }
  })()`
  try {
    await assert.rejects(Box.open("node", {allowHosts:[]}), TypeError)
    await using vm = await Box.open("node", {memory:192, allowHosts:["private:" + host]})
    const run = box => box.checked("exec", {argv:["node", "-e", code], env:{no_proxy:"", NO_PROXY:""}, timeout_ms:20000})
    assert.equal((await run(vm)).stdout, `200 hello ${host}\nrefused\n`)
  } finally {
    server.closeAllConnections()
    server.close()
  }
})
