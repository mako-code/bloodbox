import {strict as assert} from "node:assert"
import {execFileSync} from "node:child_process"
import {randomUUID} from "node:crypto"
import {existsSync} from "node:fs"
import {test} from "node:test"
import {Box, System, Session, Sessions} from "../sdk/bloodbox.mjs"

const linux = process.platform === "linux"
const native = existsSync(new URL("../build/bbtemplates.node",import.meta.url))
const skip = !linux && !native

async function sessions(options = {}, transport = "pipe") {
  const vm = await Box.open("alpine", {checkpoints:true, transport})
  try {
    await vm.write("token","base")
    const seed = await vm.template()
    // The pool owns a private reference for replacements after the
    // original template and its creator have gone away.
    try { return seed.sessions(options) }
    finally { seed.close() }
  } finally { await vm.close() }
}

for (const transport of ["pipe","shared"]) {
  test("session ownership, cleanup and nested decisions over " + transport,
       {skip: skip || transport === "shared" && (!native || !linux)}, async () => {
    let saved
    const pool = await sessions({probe:async vm => {
      saved = vm
      await vm.write("token","probe")
    }},transport)
    try {
      assert.ok(pool instanceof Sessions)
      assert.equal(pool.available,1)
      await assert.rejects(saved.read("token"),/checkout has ended/)
      const lease = await pool.acquire({timeout_ms:0})
      assert.ok(lease instanceof Session)
      const vm = lease.vm
      const pid = vm.pid
      assert.equal(vm.transport,transport)
      assert.equal(await vm.read("token"),"base")
      assert.equal(pool.available,0)
      const ticket = await vm.createSavepoint()
      await vm.write("token","draft")
      const r = await vm.batch([{op:"write",path:"token",data:"bad"},{op:"exec",cmd:"exit 5"}],
                               {atomic:true})
      assert.equal(r[1].code,5)
      assert.equal(await vm.read("token"),"draft")
      await vm.rollback(ticket)
      assert.equal(await vm.read("token"),"base")
      for (const op of ["mark","rewind","unmark","pause","boot","park","stop","restore"])
        await assert.rejects(vm.call(op),/lifecycle/)
      await assert.rejects(vm.call("trial",{cmd:":",to_mark:true}),/lifecycle/)
      const job = vm.job()
      const late = vm.batch([{op:"write",path:"token",data:"leave"},{op:"read",path:"token"}])
      const done = lease.close()
      assert.equal(vm.closed,true)
      assert.equal(vm.pid,undefined)
      assert.equal((await late)[1].stdout,"leave")
      await done
      await lease.discard()
      assert.equal(lease.closed,true)
      await pool.run(async child => {
        assert.equal(child.pid,pid)
        assert.notEqual(child,vm)
        await assert.rejects(vm.exec("touch stale"),/checkout has ended/)
        await assert.rejects(job.poll(),/checkout has ended/)
        await assert.rejects(vm.batch([{op:"ping"}]),/checkout has ended/)
        await assert.rejects(vm.fork(),/checkout has ended/)
        await vm.abort()
        await vm.close()
        assert.equal(await child.read("token"),"base")
        await child.checked("exec",{cmd:"test ! -e stale"})
        const branch = await child.fork()
        try { assert.equal(await branch.read("token"),"base") }
        finally { await branch.close() }
      })
    } finally { await pool.close() }
  })
}

test("FIFO waiters, deadlines and abort preserve available capacity",{skip},async () => {
  const pool = await sessions({size:2,probe:null})
  try {
    const [a,b] = await Promise.all([pool.acquire(),pool.acquire()])
    assert.notEqual(a.vm.pid,b.vm.pid)
    await assert.rejects(pool.acquire({timeout_ms:0}), /Timed out/)
    await assert.rejects(pool.acquire({timeout_ms:15}), /Timed out/)
    await assert.rejects(pool.acquire({timeout_ms:-1}), RangeError)
    const signal = new AbortController()
    const first = pool.acquire()
    const cancelled = pool.acquire({signal:signal.signal})
    const second = pool.acquire()
    assert.equal(pool.waiting,3)
    signal.abort(new Error("not needed"))
    await assert.rejects(cancelled,/not needed/)
    assert.equal(pool.waiting,2)
    const pid = a.vm.pid
    await a.close()
    const c = await first
    assert.equal(c.vm.pid,pid)
    assert.equal(pool.waiting,1)
    await c.close()
    const d = await second
    assert.equal(d.vm.pid,pid)
    await Promise.all([d.close(),b.close()])
    assert.equal(pool.available,2)
    const output = await Promise.all(Array.from({length:32},(_,i) => pool.run(async vm => {
      assert.equal(await vm.read("token"),"base")
      await vm.write("token",String(i))
      return vm.read("token")
    })))
    assert.deepEqual(output,Array.from({length:32},(_,i) => String(i)))
  } finally { await pool.close() }
})

test("an interrupted call or failed rewind retires the worker without replay",{skip,timeout:60000},async () => {
  const pool = await sessions()
  try {
    let called = 0, prior
    await assert.rejects(pool.run(async vm => {
      prior = vm
      called++
      await vm.write("token","crashed")
      throw new Error("cancel these edits")
    }), /cancel these edits/)
    assert.equal(prior.closed,true)
    assert.equal(called,1)
    const broken = await pool.acquire()
    const old = broken.vm.pid
    await broken.vm.createSavepoint()
    await assert.rejects(broken.close())
    assert.equal(broken.vm.closed,true)
    const abort = new AbortController()
    let markStarted
    const started = new Promise(resolve => { markStarted = resolve })
    const active = pool.run(async vm => {
      assert.notEqual(vm.pid,old)
      prior = vm
      const pending = vm.exec("sleep 30")
      markStarted()
      return pending
    }, {signal:abort.signal})
    await started
    abort.abort(new Error("stop running"))
    await assert.rejects(active,/stop running/)
    assert.equal(prior.closed,true)
    await assert.rejects(prior.write("token","late"),/checkout has ended/)
    assert.equal(await pool.run(vm => vm.read("token")),"base")
    await pool.run(vm => vm.close())
    assert.equal(await pool.run(vm => vm.read("token")),"base")
  } finally { await pool.close() }
})

test("closing the pool wakes waiters and invalidates borrowed handles",{skip},async () => {
  const pool = await sessions()
  const lease = await pool.acquire()
  const waiting = assert.rejects(pool.acquire(),/closed/i)
  await Promise.all([pool.close(),pool.close(),waiting])
  assert.equal(pool.closed,true)
  assert.equal(pool.available,0)
  assert.equal(lease.closed,true)
  await assert.rejects(lease.vm.info(),/checkout has ended/)
  await lease.close()
  await assert.rejects(pool.run(vm => vm.info()),/closed/i)
})

test("invalid settings and failed probes release the template",{skip,timeout:60000},async () => {
  const vm = await Box.open("alpine",{checkpoints:true})
  try {
    const seed = await vm.template()
    try {
      for (const size of [0,257,1.5,true])
        await assert.rejects(seed.sessions({size}),RangeError)
      await assert.rejects(seed.sessions({probe:""}),TypeError)
      await assert.rejects(seed.sessions({size:2,probe:"false"}))
      await assert.rejects(seed.sessions({probe:async () => false}),/probe failed/)
      await assert.rejects(seed.sessions({probe:v => v.close()}))
      let n = 0
      const pool = await seed.sessions({probe:() => ++n !== 2})
      try {
        const lease = await pool.acquire()
        await lease.discard()
        await assert.rejects(pool.acquire(),/probe failed/)
        assert.equal((await pool.run(vm => vm.exec("echo yes"))).stdout,"yes\n")
      } finally { await pool.close() }
    } finally { seed.close() }
    await assert.rejects(seed.sessions(),/closed/)
  } finally { await vm.close() }
})

test("stale handles cannot address the same process restored from a template",{skip},async () => {
  const source = await Box.open("alpine",{checkpoints:true})
  try {
    const process = await source.popen("cat")
    const seed = await source.template()
    try {
      const pool = await seed.sessions()
      try {
        const stale = await pool.run(vm => vm.attachProcess(process.id))
        await pool.run(async vm => {
          const active = vm.attachProcess(process.id)
          try {
            assert.equal(stale.id,active.id)
            await assert.rejects(stale.kill(),/checkout has ended/)
            await stale.close()
            assert.deepEqual((await active.communicate("alive")).stdout,Buffer.from("alive"))
          } finally { await active.close() }
        })
      } finally { await pool.close() }
    } finally { seed.close(); await process.close() }
  } finally { await source.close() }
})

test("whole-system sessions rewind the service and its disk",{skip:!linux ||
     !existsSync("build/systems/alpine.ext4"),timeout:60000},async () => {
  const disk = randomUUID()
  execFileSync("./bloodbox",["volume","import",disk,"build/systems/alpine.ext4"])
  try {
    const vm = await System.open(disk,{kernel:null,port:"agent"})
    try {
      await vm.waitAgent()
      await vm.write("x","original")
      const seed = await vm.template()
      try {
        const pool = await seed.sessions()
        try {
          await pool.run(async v => {
            assert.ok(v instanceof System)
            await v.write("x","other")
            await v.checked("exec",{cmd:"sync"})
          })
          assert.equal(await pool.run(v => v.read("x")),"original")
        } finally { await pool.close() }
      } finally { seed.close() }
    } finally { await vm.close() }
  } finally { execFileSync("./bloodbox",["volume","delete",disk]) }
})
