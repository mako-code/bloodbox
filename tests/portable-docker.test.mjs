import {strict as assert} from "node:assert"
import {existsSync} from "node:fs"
import {test} from "node:test"
import {Box} from "../sdk/bloodbox.mjs"

const mac = process.platform === "darwin"
const image = mac ? "macos/build/images/docker.img" : "build/docker.sqfs"
test("the guest engine requires an explicit matching configuration",async () => {
  await assert.rejects(Box.open("alpine",{docker:true}),TypeError)
  await assert.rejects(Box.open("docker",{docker:"true"}),TypeError)
  if (mac) await assert.rejects(Box.open("docker"),TypeError)
})

test("guest engine and live container survive rollback and branching",
     {skip:!existsSync(image),timeout:120000},async () => {
  const vm = await Box.open("docker",{docker:true,checkpoints:true,snapshot:mac ? true : undefined})
  const check = (v,cmd) => v.checked("exec",{cmd,timeout_ms:60000})
  try {
    assert.equal((await vm.info()).docker,true)
    if (!mac) await check(vm,"docker import /opt/images/alpine.tar.gz alpine")
    await check(vm,"docker run -d --name sample --pull=never --network=none --cap-drop=ALL " +
                   "--security-opt=no-new-privileges alpine /bin/sleep 120")
    const read = async v => (await check(v,"docker exec sample /bin/cat /tmp/value")).stdout
    const write = (v,value) => check(v,"docker exec sample /bin/sh -c 'echo " + value + " >/tmp/value'")
    await write(vm,"before")
    const ticket = await vm.createSavepoint()
    await write(vm,"after")
    assert.equal(await read(vm),"after\n")
    await vm.rollback(ticket)
    assert.equal(await read(vm),"before\n")
    const other = await vm.fork()
    try {
      assert.equal((await other.info()).docker,true)
      assert.equal(await read(other),"before\n")
      await write(other,"fork")
      assert.equal(await read(other),"fork\n")
      assert.equal(await read(vm),"before\n")
    } finally { await other.close() }
  } finally { await vm.close() }
})
