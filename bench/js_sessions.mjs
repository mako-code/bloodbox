#!/usr/bin/env node
// Same interactive repair as sessions.py. The new-VM control and reuse
// both start at an identical prepared template. Run interruption checks
// only after timing, so replacing workers cannot bias either comparison.
import {strict as assert} from "node:assert"
import {writeFileSync, renameSync, mkdirSync, existsSync} from "node:fs"
import {cpus, release, loadavg, availableParallelism} from "node:os"
import {dirname, resolve} from "node:path"
import {parseArgs} from "node:util"
import {root, runtime, hashes, number, select, stats, order, memory, clock} from "./js_measure.mjs"
import {Box} from "../sdk/bloodbox.mjs"

const {values} = parseArgs({options:{
  output:{type:"string",default:resolve(root,"bench/results/js-sessions-"+runtime+".json")},
  rounds:{type:"string",default:"4"}, tasks:{type:"string",default:"64"},
  sizes:{type:"string",default:"1,4,16"}, images:{type:"string",default:"alpine,ubuntu,python-ready,node"},
  modes:{type:"string",default:"branch,trained,sessions"}, transports:{type:"string",default:"pipe,shared"},
  interrupts:{type:"string",default:"2"}
}})
const rounds = number(values,"rounds",1,256), tasks = number(values,"tasks",1,4096)
const interrupts = number(values,"interrupts",0,128)
const sizes = values.sizes.split(",").map(Number)
assert.ok(new Set(sizes).size === sizes.length && sizes.every(x =>
  Number.isInteger(x) && x >= 1 && x <= Math.min(tasks,64)), "invalid --sizes")
const cells = {alpine:"shell",ubuntu:"shell","python-ready":"python",node:"javascript"}
const images = select(values,"images",Object.keys(cells))
const transports = select(values,"transports",["pipe","shared"])
const modes = select(values,"modes",["branch","trained","sessions"])
const files = ["bench/js_sessions.mjs","bench/js_measure.mjs","sdk/bloodbox.mjs",
  "sdk/templates.mjs","sdk/rpc.mjs","sdk/sessions.mjs","sdk/artifacts.mjs","build/bloodbox","build/initrd",
  "build/vmlinux",...images.map(x=>"build/"+x+".sqfs")]
if (existsSync(resolve(root,"build/bbtemplates.node"))) files.push("build/bbtemplates.node")
const report = {started_utc:new Date().toISOString(),complete:false,runtime,
  version:process.versions[runtime],host:release(),cpu:cpus()[0].model,logical:availableParallelism(),
  sha256:hashes(files),rounds,tasks,modes,images,transports,sizes,interrupts,guest_mib:192,vcpus:1,
  notes:"Each lane issues one checkout at a time. Four guest calls must restore a counter and a file. "+
    "Checkout through release excludes reading controller PSS. Dispatch includes the sampling. "+
    "Inclusive throughput includes training or preparing capacity, probes and closing it. Template creation, "+
    "revocation and cancellation tests are outside the timed interval.",
  trials:[]}
const output = resolve(values.output)
mkdirSync(dirname(output),{recursive:true})
const save = () => writeFileSync(output+".partial",JSON.stringify(report)+"\n")

async function repair(vm, language, i) {
  const value = 5 + i%191
  const source = {
    shell:'n=$((n+1)); read -r factor <rule; printf "%s %s\\n" "$n" "$((factor*'+value+'))"',
    python:"n+=1; print(n, int(open('rule').read())*"+value+")",
    javascript:"console.log(++n, Number(require('fs').readFileSync('rule','utf8'))*"+value+")"
  }[language]
  async function step(attempt) {
    const r = await vm.checked(language,{source})
    assert.ok(r.running && !r.stderr && !r.stdout_truncated)
    const match = /^(\d+) (\d+)\n$/.exec(r.stdout)
    assert.ok(match && Number(match[1]) === attempt,"incorrect interpreter state")
    return Number(match[2])
  }
  assert.equal(await vm.read("rule"),"2\n")
  const observed = await step(1)
  assert.equal(observed, 2*value)
  const expected = (3+i%2)*value
  const adjustment = (expected-observed)/value
  assert.ok(adjustment === 1 || adjustment === 2)
  await vm.write("rule",adjustment === 1 ? "3\n" : "4\n")
  assert.equal(await step(2),expected)
}

async function measure(seed, language, transport, mode, size) {
  const begin = clock()
  const probe = vm => repair(vm,language,237)
  const pool = mode === "sessions" ? await seed.sessions({size,probe}) : null
  const learned = mode === "trained" ? await seed.trained(probe) : null
  const trained_pages = learned?.trainedPages ?? 0
  const prepared = clock()
  const rows = [], expired = []
  async function lane(lane) {
    for (let i=lane;i<tasks;i+=size) {
      const start = clock()
      const lease = pool && await pool.acquire({timeout_ms:180000})
      const vm = lease ? lease.vm : await (learned ?? seed).branch()
      const taken = clock()
      let answered, measured, pss
      const pid = vm.pid
      try {
        assert.equal(vm.transport,transport)
        await repair(vm,language,i)
        answered = clock()
        pss = memory(pid)
        measured = clock()
      } finally { await (lease ?? vm).close() }
      const end = clock()
      assert.ok(vm.closed)
      if (lease) expired.push(vm)
      rows.push({i,lane,pid,checkout_us:taken-start,work_us:answered-taken,answer_us:answered-start,
        release_us:end-measured,total_us:answered-start+end-measured,controller_pss_kib:pss})
    }
  }
  let dispatched
  try {
    const lanes = await Promise.allSettled(Array.from({length:size},(_,i) => lane(i)))
    dispatched = clock()
    for (const result of lanes) if (result.status === "rejected") throw result.reason
    assert.equal(rows.length,tasks)
    if (pool) assert.equal(pool.available,size)
  } finally {
    learned?.close()
    await pool?.close()
  }
  const end = clock()
  const ids = new Set(rows.map(r => r.pid))
  assert.equal(ids.size,pool ? size : tasks)
  for (const pid of ids) assert.ok(!existsSync("/proc/"+pid),"controller did not exit")
  for (const vm of expired) {
    await assert.rejects(vm.read("rule"),/checkout has ended/)
    await assert.rejects(vm.batch([{op:"ping"}]),/checkout has ended/)
    await assert.rejects(vm.job().poll(),/checkout has ended/)
  }
  const summary = Object.fromEntries(
    ["checkout_us","work_us","answer_us","release_us","total_us","controller_pss_kib"]
      .map(k=>[k,stats(rows.map(r=>r[k]))]))
  return {prep_us:prepared-begin,shutdown_us:end-dispatched,elapsed_us:end-begin,
    inclusive_per_s:tasks*1e6/(end-begin),dispatch_per_s:tasks*1e6/(dispatched-prepared),
    processes:ids.size,trained_pages,stale_rejections:3*expired.length,summary,rows,load:loadavg()}
}

async function checkInterruptions(seed, language, size) {
  const pool = await seed.sessions({size})
  const observed = []
  try {
    for (let i=0;i<interrupts;i++) {
      const held = await Promise.all(Array.from({length:size-1},()=>pool.acquire()))
      let didStart, previous
      const started = new Promise(resolve => { didStart = resolve })
      const active = new AbortController(), queued = new AbortController()
      const running = pool.run(async vm => {
        previous = vm
        await vm.write("rule","bad")
        const pending = vm.exec("sleep 30")
        didStart(vm.pid)
        return pending
      },{signal:active.signal})
      const old = await Promise.race([started,running.then(()=>assert.fail("command ended early"))])
      const waiting = pool.acquire({signal:queued.signal})
      assert.equal(pool.waiting,1)
      queued.abort(new Error("cancel queued"))
      await assert.rejects(waiting,/cancel queued/)
      assert.equal(pool.waiting,0)
      active.abort(new Error("cancel active"))
      await assert.rejects(running,/cancel active/)
      assert.ok(!existsSync("/proc/"+old))
      const replacement = await pool.run(async vm => {
        assert.notEqual(vm.pid,old)
        await assert.rejects(previous.write("rule","bad"),/checkout has ended/)
        await repair(vm,language,i)
        return vm.pid
      },{timeout_ms:30000})
      observed.push({old,replacement})
      await Promise.all(held.map(lease=>lease.close()))
      assert.equal(pool.available,size)
    }
  } finally { await pool.close() }
  return observed
}

save()
for (const image of images) for (const transport of transports) {
  const language = cells[image]
  const source = await Box.open(image,{memory:192,transport})
  let seed, capture_us
  try {
    await source.write("rule","2\n")
    await source.checked(language,{source:language === "javascript" ? "globalThis.n=0" : "n=0"})
    const begin = clock()
    seed = await source.template()
    capture_us = clock()-begin
  } finally { await source.close() }
  try {
    for (const size of sizes) {
      const trials = Object.fromEntries(modes.map(mode => [mode,{image,language,transport,mode,size,
        storage:seed.storage,capture_us,samples:[]}]))
      for (let i=0;i<rounds;i++) {
        for (const [position,mode] of order(modes,i).entries()) {
          const sample = await measure(seed,language,transport,mode,size)
          trials[mode].samples.push({...sample,round:i,position})
          console.log(image,transport,size,mode,i,sample.summary.total_us.p50)
        }
      }
      if (interrupts && trials.sessions)
        trials.sessions.interrupted = await checkInterruptions(seed,language,size)
      report.trials.push(...Object.values(trials))
      save()
    }
  } finally { seed.close() }
}
assert.deepEqual(hashes(files),report.sha256)
report.complete = true
report.finished_utc = new Date().toISOString()
save()
renameSync(output+".partial",output)
