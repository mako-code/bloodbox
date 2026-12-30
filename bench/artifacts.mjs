// One fresh Node or Bun process per measurement. Invoke via artifacts.py.
import {strict as assert} from "node:assert"
import {readFileSync} from "node:fs"
import {Box} from "../sdk/bloodbox.mjs"
import {clock, memory, runtime} from "./js_measure.mjs"

const [n,mode,transport] = process.argv.slice(2)
const size = Number(n)
assert.ok(Number.isInteger(size) && size > 0 && size <= 256<<20)
assert.ok(["sealed","bytes"].includes(mode))
const options = {memory:Math.max(192,(size>>20)*3+128),transport}
const rss = () => Number(/^VmHWM:\s+(\d+)/m.exec(readFileSync("/proc/self/status","utf8"))[1])
const src = await Box.open("alpine",options)
let dst, data
try {
  dst = await Box.open("ubuntu",options)
  const hash = (await src.checked("exec",{
    cmd:"head -c "+size+" /dev/urandom > data && sha256sum data",timeout_ms:60000})).stdout
  await dst.checked("exec",{cmd:"test ! -e data"})
  const limit = {max_bytes:size}
  const before = rss()
  const cpu = process.cpuUsage()
  const start = clock()
  data = mode === "sealed" ? await src.openArtifact("data",limit) : await src.get("data",limit)
  const mid = clock()
  const sent = await dst.put("data",data,limit)
  data.close?.()
  const end = clock()
  const used = process.cpuUsage(cpu)
  const after = rss()
  assert.equal(sent.size_bytes,size)
  const received = await dst.checked("exec",{cmd:"sha256sum data",timeout_ms:60000})
  assert.equal(received.stdout,hash)
  console.log(JSON.stringify({client_version:process.versions[runtime],digest:hash.split(" ")[0],
    bytes:sent.size_bytes,download_us:mid-start,upload_us:end-mid,client_cpu_us:used.user+used.system,
    before_kib:before,peak_kib:after,vmm_pss_kib:memory(src.pid)+memory(dst.pid),guest_mib:options.memory}))
} finally {
  data?.close?.()
  await Promise.all([src.close(),dst?.close()])
}
