import { strict as assert } from "node:assert"
import { existsSync } from "node:fs"
import { test } from "node:test"
import { Box } from "../sdk/bloodbox.mjs"

const havePython = process.platform === "darwin" ? process.env.BLOODBOX_TEST_LARGE === "1" :
                   existsSync("build/python.sqfs")

test("idle guest loopback", async () => {
  const vm = await Box.open("alpine")
  try {
    assert.deepEqual(await vm.connections(), [])
    await assert.rejects(vm.waitPort(7114, {timeout_ms:35}))
    assert.ok((await vm.tcp(7114, "", {timeout_ms:35})).timed_out)
    await vm.connection(7).close()
  } finally { await vm.close() }
})

test("HTTP request and an accepted stream in a branch", {skip:!havePython}, async () => {
  const vm = await Box.open("python", {memory:256, checkpoints:true})
  try {
    await vm.write("page","hello guest")
    const proc = await vm.popen(["python3","-m","http.server","7114","--bind","127.0.0.1"])
    await vm.waitPort(7114)
    assert.equal(await (await vm.http(7114,"/page")).text(),"hello guest")
    const socket = await vm.connect(7114)
    await socket.sendAll("GET /pa")
    const child = await vm.fork()
    try {
      for (const target of [child,vm]) {
        const c = target.connection(socket.id)
        assert.equal((await target.connections())[0].sent, 7)
        await c.sendAll("ge HTTP/1.0\r\n\r\n")
        assert.equal(String(await c.readExactly(5)),"HTTP/")
        await c.close()
        assert.deepEqual(await target.connections(), [])
      }
    } finally { await child.close() }
    await proc.close()
  } finally { await vm.close() }
})
