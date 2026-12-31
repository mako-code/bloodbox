import {strict as assert} from "node:assert"
import {copyFileSync, existsSync, linkSync, readlinkSync, readdirSync, renameSync, rmSync} from "node:fs"
import {test} from "node:test"
import {spawnSync} from "node:child_process"
import {fileURLToPath} from "node:url"
import {Box, Template, ToolError} from "../sdk/bloodbox.mjs"

const linux = process.platform === "linux"
const native = existsSync(new URL("../build/bbtemplates.node", import.meta.url))

for (const storage of ["file","memory"]) {
  const skip = linux ? storage === "memory" && !native : !native || storage === "memory"
  test(storage + " template survives parent and independent branches survive disposal",
    {skip}, async () => {
      const vm = await Box.open("alpine", {checkpoints:true})
      let seed, children
      try {
        await vm.write("token","first")
        await vm.shell("n=14")
        seed = await vm.template({storage})
        assert.ok(seed instanceof Template)
        assert.equal(seed.storage,storage)
        assert.equal(seed.closed,false)
        await vm.write("token","parent")
        await vm.shell("n=12")
      } finally { await vm.close() }
      try {
        const opening = [seed.branch(), seed.branch()]
        seed.close()
        children = await Promise.all(opening)
        const [left,right] = children
        assert.equal(seed.closed,true)
        await assert.rejects(seed.branch(),/closed/i)
        assert.equal(await left.read("token"),"first")
        await left.write("token","left")
        assert.equal(await right.read("token"),"first")
        await right.shell("n=104")
        assert.equal((await left.shell("echo $n")).stdout,"14\n")
        const next = await left.fork({storage})
        try {
          assert.equal(await next.read("token"),"left")
          await next.write("token","other")
          assert.equal(await left.read("token"),"left")
        } finally { await next.close() }
      } finally {
        seed.close()
        await Promise.all((children ?? []).map(c => c.close()))
      }
    })
}

test("a write issued after fork stays in the source while the child boots", async () => {
  const vm = await Box.open("alpine", {checkpoints:true})
  try {
    const first = vm.write("token","first")
    const child = vm.fork()
    const last = vm.write("token","last")
    const [,branch] = await Promise.all([first, child, last])
    try {
      assert.equal(await vm.read("token"),"last")
      assert.equal(await branch.read("token"),"first")
    } finally { await branch.close() }
  } finally { await vm.close() }
})

test("a second attempt to fork does not see later writes", {skip:!linux || !native}, async () => {
  const path = fileURLToPath(new URL("../state/.boot.alpine.84.1", import.meta.url)), kept = path + ".kept"
  await (await Box.open("alpine", {memory:84})).close()
  for (const transport of ["pipe", "shared"]) {
    const vm = await Box.open("alpine", {memory:84, transport})
    try {
      await vm.write("n","before")
      // The source still finds its own file, but the branch finds another one.
      linkSync(path, kept)
      copyFileSync(path, path + ".other")
      renameSync(path + ".other", path)
      assert.equal((await vm.info()).layers, true)
      const forks = [vm.fork(), vm.fork()]
      const later = [vm.write("n","after"), vm.exec("cat n")]
      const last = vm.fork()
      for (const child of await Promise.all(forks)) {
        assert.equal(await child.read("n"),"before")
        await child.close()
      }
      assert.equal((await later[1]).stdout,"after")
      const child = await last
      assert.equal(await child.read("n"),"after")
      await child.close()
    } finally {
      rmSync(kept, {force:true})
      await vm.close()
    }
  }
})

test("the process for the next fork has started, and ends with its source", {skip:linux || !native}, async () => {
  const pids = () => spawnSync("pgrep", ["-P", String(process.pid), "bloodbox"]).stdout.toString().split("\n").filter(Boolean).map(Number)
  const vm = await Box.open("alpine", {checkpoints:true})
  const next = known => pids().filter(pid => !known.includes(pid))
  try {
    const first = await vm.fork()
    const [spare, ...more] = next([vm.pid, first.pid])
    assert.deepEqual(more, [])
    await vm.write("token","later")
    const second = await vm.fork()
    assert.equal(second.pid, spare)
    assert.equal(await second.read("token"),"later")
    const [idle] = next([vm.pid, first.pid, second.pid])
    process.kill(idle, "SIGKILL")
    while (pids().includes(idle)) await new Promise(resolve => setTimeout(resolve, 5))
    const third = await vm.fork()
    assert.equal(await third.read("token"),"later")
    await Promise.all([first, second, third].map(c => c.close()))
  } finally { await vm.close() }
  assert.deepEqual(pids(), [])
})

test("a fork that fails leaves no process and no VM", {skip:!native}, async () => {
  const vm = await Box.open("alpine", {checkpoints:true})
  const child = vm.fork()
  await new Promise(resolve => setImmediate(resolve))
  process.kill(vm.pid, "SIGKILL")
  await assert.rejects(child)
  await vm.close()
  assert.equal(spawnSync("pgrep", ["-P", String(process.pid), "bloodbox"]).stdout.toString(), "")
})

test("Linux descriptor exchanges stay ordered with writes and failed training", {skip:!linux}, async () => {
  const vm = await Box.open("ubuntu", {memory:128})
  try {
    for (const storage of native ? ["memory","file"] : ["file"]) {
      await assert.rejects(vm.template({storage, warmup:"exit 8"}), ToolError)
      const before = vm.write("n","before")
      const saving = vm.template({storage, warmup:"echo discarded >n"})
      const after = vm.write("n","later")
      const [,seed] = await Promise.all([before,saving,after])
      try {
        assert.equal(await vm.read("n"),"later")
        const child = await seed.branch()
        try {
          assert.equal(await child.read("n"),"before")
          await child.write("n","changed")
          await child.rewind()
          assert.equal(await child.read("n"),"before")
        } finally { await child.close() }
      } finally { seed.close() }
    }
    await assert.rejects(vm.call("template"), /descriptor exchange/)
    for (const bad of [{storage:"unknown"}, {warmup:""}, {warmup:"\0"}, {warmup_op:"bad"},
      {timeout_ms:120001}, {precise:2}, {extra:"unrecognized"}])
      await assert.rejects(vm.template(bad), TypeError)
    await assert.rejects(vm.sealTemplate(), /seedable/)
  } finally { await vm.close() }
})

test("Linux can seal RAM once while retaining a live independent VM", {skip:!linux || !native}, async () => {
  for (const bad of [{seedable:1}, {seedable:true, snapshot:"old"},
      {seedable:true,pagePolicy:"huge"}, {seedable:true,sparseRam:true}])
    await assert.rejects(Box.open("alpine",bad), TypeError)
  const cpus = existsSync(new URL("../build/vmlinux-smp", import.meta.url)) ? 2 : 1
  const vm = await Box.open("alpine",{seedable:true,ramReadahead:true,cpus,memory:192})
  try {
    assert.equal((await vm.info()).seedable,true)
    await vm.mark()
    await assert.rejects(vm.sealTemplate(),ToolError)
    await vm.unmark()
    await vm.write("n","sealed")
    const seed = await vm.sealTemplate()
    try {
      await assert.rejects(vm.sealTemplate(), /seedable/)
      await assert.rejects(vm.call("seal_template"), /descriptor exchange/)
      await vm.write("n","changed")
      const branch = await seed.branch()
      try {
        assert.equal((await branch.info()).seedable,false)
        assert.equal(await branch.read("n"),"sealed")
        await branch.write("n","child")
        assert.equal(await vm.read("n"),"changed")
      } finally { await branch.close() }
    } finally { seed.close() }
    await vm.rewind()
    assert.equal(await vm.read("n"),"sealed")
  } finally { await vm.close() }
})

for (const storage of ["file","memory"]) for (const precise of [true,false]) {
  const options = precise ? {transport:"shared",burstUs:64,spinUs:64} : {}
  test(storage + " template learns an isolated " + (precise ? "precise" : "coarse") + " exercise",
       {skip:!linux || !native,timeout:60000},async () => {
    const vm = await Box.open("alpine",options)
    let source, trained, retrained, probe, workers
    try {
      await vm.write("token","base")
      await vm.checked("shell",{source:"n=42"})
      // Older host kernels record a plan but cannot apply it.
      const {prefetch} = await vm.info()
      const applied = template => prefetch ? template.trainedPages : 0
      source = await vm.template({storage})
      await vm.close()
      assert.equal(source.trainedPages,0)
      const learning = source.trained(async trial => {
        probe = trial
        assert.equal((await trial.info()).burst_us,0)
        assert.equal(await trial.read("token"),"base")
        await trial.write("token","training only")
        await trial.checked("shell",{source:"n=24"})
        return trial.exec("test -e token")
      },{precise})
      source.close()
      trained = await learning
      assert.equal(probe.closed,true)
      assert.equal(trained.storage,storage)
      assert.ok(trained.trainedPages > 0)
      retrained = await trained.trained(trial => trial.exec("cat token"),{precise:!precise})
      assert.ok(retrained.trainedPages > 0)
      workers = await trained.sessions({size:2,probe:null})
      const pages = applied(trained)
      const opening = trained.branch()
      trained.close()
      const child = await opening
      try {
        const info = await child.info()
        assert.equal(info.hint_pages,pages)
        assert.equal(info.burst_us,options.burstUs ?? 0)
        assert.equal(await child.read("token"),"base")
        assert.equal((await child.shell("echo $n")).stdout,"42\n")
      } finally { await child.close() }
      await workers.run(async trial => {
        assert.equal((await trial.info()).hint_pages,pages)
        await trial.write("token","private")
      })
      const lease = await workers.acquire()
      await lease.discard()
      const a = await workers.acquire(), b = await workers.acquire()
      try {
        for (const held of [a,b]) {
          assert.equal((await held.vm.info()).hint_pages,pages)
          assert.equal(await held.vm.read("token"),"base")
        }
      } finally { await Promise.all([a.close(),b.close()]) }
      await workers.close()
      const fresh = await retrained.branch()
      try {
        assert.equal((await fresh.info()).hint_pages,applied(retrained))
        assert.equal(await fresh.read("token"),"base")
      } finally { await fresh.close() }
    } finally {
      await workers?.close()
      retrained?.close()
      trained?.close()
      source?.close()
      await vm.close()
    }
  })
}

test("rejected exercises leave the template usable",{skip:!linux || !native},async () => {
  const vm = await Box.open()
  try {
    const seed = await vm.template()
    try {
      await assert.rejects(seed.trained(null),TypeError)
      await assert.rejects(seed.trained(()=>true,{precise:0}),TypeError)
      await assert.rejects(seed.trained(()=>true,{typo:1}),TypeError)
      let trial
      await assert.rejects(seed.trained(async child => {
        trial = child
        await child.write("temp","not part of template")
        throw new Error("training interrupted")
      }),/training interrupted/)
      assert.equal(trial.closed,true)
      await assert.rejects(seed.trained(v => v.exec("exit 7")),/exercise failed/)
      await assert.rejects(seed.trained(() => false),/exercise failed/)
      const clean = await seed.branch()
      try { await clean.checked("exec",{cmd:"test ! -e temp"}) }
      finally { await clean.close() }
    } finally { seed.close() }
    await assert.rejects(seed.trained(() => true),/closed/i)
  } finally { await vm.close() }
  const unprepared = await Box.open("alpine",{prefetch:false})
  try {
    const base = await unprepared.template()
    try { await assert.rejects(base.trained(()=>true),/prefetch/) }
    finally { base.close() }
  } finally { await unprepared.close() }
})

test("closed templates release all their descriptors", {skip:!linux}, async () => {
  function references() {
    return readdirSync("/proc/self/fd").flatMap(n => {
      try {
        const link = readlinkSync("/proc/self/fd/" + n)
        return /memfd:bloodbox-template|\/state\/\.saving-/.test(link) ? [link] : []
      } catch { return [] }
    }).sort()
  }
  const before = references()
  const vm = await Box.open("alpine")
  try {
    const seeds = await Promise.all(Array.from({length:6}, (_, i) =>
      vm.template({storage:native && i%2 ? "memory" : "file"})))
    try {
      assert.equal(references().length, before.length+6)
      if (native) {
        const active = await Promise.all(seeds.map(seed => seed.trained(v => v.exec(":"))))
        try {
          // Six images and six hint files, each shared by reference.
          assert.equal(references().length,before.length+12)
          for (const seed of seeds) seed.close()
          assert.equal(references().length,before.length+12)
        } finally { for (const seed of active) seed.close() }
      }
    }
    finally { for (const seed of seeds) seed.close() }
  } finally { await vm.close() }
  assert.deepEqual(references(),before)
})
