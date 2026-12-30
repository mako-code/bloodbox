#!/usr/bin/env node
// Paired measurements on Linux. Each mode gets a fresh VM per round.
// Validate the real responses, retain individual timings and account for
// CPU in both the JS process and the VMM, including the burst worker.
import {strict as assert} from "node:assert"
import {root, runtime, hashes, number, select, stats, order, memory, clock} from "./js_measure.mjs"
import {writeFileSync, renameSync, mkdirSync} from "node:fs"
import {cpus, release, loadavg, availableParallelism} from "node:os"
import {dirname, resolve} from "node:path"
import {parseArgs} from "node:util"
import {Box} from "../sdk/bloodbox.mjs"

const {values} = parseArgs({options:{
  output:{type:"string",default:resolve(root,"bench/results/js-"+runtime+".json")},
  rounds:{type:"string",default:"8"}, calls:{type:"string",default:"1024"},
  images:{type:"string",default:"alpine,ubuntu"},
  jobs:{type:"string",default:"ping,read,write,mixed,batch,binary,exec"},
  modes:{type:"string",default:"pipe,shared,spin,burst"},
  spin:{type:"string",default:"128"}, burst:{type:"string",default:"64"}
}})

const rounds = number(values,"rounds",1,1000), calls = number(values,"calls",1,1000000)
const spinUs = number(values,"spin",1,128), burstUs = number(values,"burst",1,128)
const configs = {
  pipe:{transport:"pipe"}, shared:{transport:"shared"},
  spin:{transport:"shared",spinUs}, burst:{transport:"shared",spinUs,burstUs}
}
const images = select(values,"images",["alpine","ubuntu"])
const modes = select(values,"modes",Object.keys(configs))
const jobs = select(values,"jobs",["ping","read","write","mixed","batch","binary","exec"])
const output = resolve(values.output)
const files = ["bench/js_channel.mjs","bench/js_measure.mjs","sdk/sessions.mjs","sdk/artifacts.mjs",
  "sdk/bloodbox.mjs","sdk/rpc.mjs","sdk/templates.mjs",
  "build/bloodbox","build/initrd","build/vmlinux",...images.map(x=>"build/"+x+".sqfs")]
if (modes.some(m=>m!=="pipe")) files.push("build/bbtemplates.node")
const info = {started_utc:new Date().toISOString(),complete:false,runtime,
  version:process.versions[runtime],host:release(),cpu:cpus()[0].model,logical:availableParallelism(),
  sha256:hashes(files),rounds,calls,modes,configs,images,jobs,guest_mib:64,vcpus:1,
  notes:"Each timed request includes JS result checks. mixed includes one write, read and ping. "+
    "batch groups 32 alternating writes and reads. binary writes and reads 256 KiB. "+
    "CPU is user plus system time per request group. Resident memory covers the VMM only.",
  trials:[]}
const partial = output+".partial"
mkdirSync(dirname(output),{recursive:true})
const save = () => writeFileSync(partial,JSON.stringify(info)+"\n")
async function workload(vm, job) {
  const token = "agent-ready-1234"
  await vm.write("token", token)
  if (job === "ping") return [1,1,async () => assert.equal((await vm.call("ping")).ok,true)]
  if (job === "read") return [1,1,async () => assert.equal(await vm.read("token"),token)]
  if (job === "write") return [1,1,async i => {
    const r = await vm.write("token",String(i))
    assert.ok(r.ok && !r.stderr)
  }]
  if (job === "mixed") return [3,3,async i => {
    const s = String(i)
    await vm.write("token",s)
    assert.equal(await vm.read("token"),s)
    assert.ok((await vm.call("ping")).ok)
  }]
  if (job === "batch") return [32,32,async i => {
    const requests = Array.from({length:32},(_,j) => j%2 ? {op:"read",path:"token"} :
      {op:"write",path:"token",data:String(i*32+j)})
    const results = await vm.batch(requests)
    assert.equal(results.length,32)
    for (let j=0;j<32;j+=2) {
      assert.ok(results[j].ok && results[j+1].ok)
      assert.equal(results[j+1].stdout,requests[j].data)
    }
  }]
  if (job === "binary") {
    const data = Buffer.alloc(262144,0xa5)
    return [128,2,async i => {
      data.writeUInt32LE(i)
      await vm.write("token",data)
      assert.ok(data.equals(await vm.read("token",{binary:true})))
    }]
  }
  return [8,1,async i => {
    const r = await vm.exec("printf "+i)
    assert.ok(r.ok && !r.stderr)
    assert.equal(r.stdout,String(i))
  }]
}

async function measure(image,mode,round,position) {
  const start = clock()
  const vm = await Box.open(image,configs[mode])
  try {
    const ready_us = clock()-start
    assert.equal(vm.transport,configs[mode].transport)
    assert.equal((await vm.info()).burst_us,configs[mode].burstUs??0)
    const jobsHere = order(jobs,round+position)
    for (const job of jobsHere) {
      const [divider,operations,run] = await workload(vm,job)
      const count = Math.ceil(calls/divider)
      const latency_us = []
      for (let k=0;k<Math.min(32, count);k++) await run(k+count)
      const first = await vm.metrics()
      const base = process.cpuUsage()
      const begin = clock()
      for (let k=0;k<count;k++) {
        const ts = clock()
        await run(k)
        latency_us.push(Math.round((clock()-ts)*1000)/1000)
      }
      const total_us = clock()-begin
      const cpu = process.cpuUsage(base)
      const end = await vm.metrics()
      if (job==="write") assert.equal(await vm.read("token"),String(count-1))
      const summary = stats(latency_us)
      info.trials.push({image,mode,round,position,job,job_position:jobsHere.indexOf(job),
        ready_us,operations,count,total_us,latency_us,summary,vmm_cpu_us:(end.cpu_us-first.cpu_us)/count,
        client_cpu_us:(cpu.user+cpu.system)/count,pss_kib:memory(vm.pid),load:loadavg()})
      console.log(image,round,mode,job,"n="+count,"p50="+summary.p50,"p95="+summary.p95)
    }
  } finally { await vm.close() }
  save()
}

save()
for (let i=0;i<rounds;i++) {
  for (const image of order(images,i)) {
    const orderHere = order(modes,i)
    for (const [j,mode] of orderHere.entries()) await measure(image,mode,i,j)
  }
}
assert.deepEqual(hashes(files),info.sha256)
info.complete=true
info.finished_utc=new Date().toISOString()
save()
renameSync(partial,output)
