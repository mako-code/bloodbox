// Reuse a prepared VM only inside one trust domain. A checkout has its
// own controller view. All child handles use that view, including after
// the same worker is checked out again.
export const checkout = Symbol("bloodbox checkout")
export const worker = Symbol("session worker branch")
const token = Symbol()
const start = Symbol()

export class Session {
  #release
  #done
  constructor(key, vm, release) {
    if (key !== token) throw new TypeError("Use sessions.acquire()")
    this.vm = vm
    this.#release = release
  }
  get closed() { return Boolean(this.#done) || this.vm.closed }
  #finish(keep) {
    if (!this.#done) {
      this.#done = this.#release(keep)
      this.#release = null
    }
    return this.#done
  }
  close() { return this.#finish(true) }
  discard() { return this.#finish(false) }
  [Symbol.asyncDispose]() { return this.close() }
}

export class Sessions {
  #seed
  #probe
  #slots
  #idle = []
  #waiting = new Set()
  #closed = false
  #closing
  constructor(key, seed, size, probe) {
    if (key !== token) throw new TypeError("Use template.sessions()")
    this.#seed = seed
    this.#probe = probe
    this.#slots = Array.from({length:size}, () => ({}))
  }
  get size() { return this.#slots.length }
  get available() { return this.#idle.length }
  get waiting() { return this.#waiting.size }
  get closed() { return this.#closed }

  async [start]() {
    try {
      await Promise.all(this.#slots.map(slot => this.#fill(slot, true)))
      return this
    } catch (error) {
      await this.close()
      throw error
    }
  }

  async #prepare(slot) {
    const vm = slot.vm = await this.#seed[worker]()
    try {
      if (this.#closed) throw new Error("Session pool closed")
      const state = await vm.info()
      if (state.state !== "ready" || (vm.image === "system" && !state.port_connected))
        throw new Error("Sessions require a ready guest agent")
      await vm.mark()
      if (this.#probe !== null) {
        const gate = {}
        const view = vm[checkout](gate)
        try {
          const result = typeof this.#probe === "string" ?
            await view.checked("exec", {cmd:this.#probe}) : await this.#probe(view)
          if (result === false || result?.ok === false) throw new Error("Session probe failed")
        } finally { gate.worker = null }
        await vm.rewind()
      }
    } catch (error) {
      await vm.abort(error)
      slot.vm = null
      throw error
    }
  }

  #fill(slot, initial = false) {
    // Store preparation failures on their slot. A caller observes the
    // failure once. Never spin on a bad image or replay a user's request.
    slot.error = null
    slot.ready = this.#prepare(slot).then(
      () => this.#offer(slot),
      error => {
        if (initial) throw error
        slot.error = error
        this.#offer(slot)
      })
    return slot.ready
  }

  #offer(slot) {
    if (this.#closed) return
    const first = this.#waiting.values().next().value
    if (first) first.resolve(slot)
    else this.#idle.push(slot)
  }

  #take(timeout, signal) {
    if (this.#closed) throw new Error("Session pool closed")
    if (timeout !== undefined && (!Number.isInteger(timeout) || timeout < 0 || timeout > 2147483647))
      throw new RangeError("Use a nonnegative timeout_ms up to 2147483647")
    signal?.throwIfAborted()
    if (this.#idle.length) return this.#idle.shift()
    if (timeout === 0) throw new Error("Timed out waiting for a session")
    return new Promise((resolve, reject) => {
      let timer
      const cancel = () => waiter.reject(signal.reason)
      const finish = fn => value => {
        if (!this.#waiting.delete(waiter)) return
        clearTimeout(timer)
        signal?.removeEventListener("abort", cancel)
        fn(value)
      }
      const waiter = {resolve:finish(resolve), reject:finish(reject)}
      this.#waiting.add(waiter)
      signal?.addEventListener("abort", cancel, {once:true})
      if (timeout !== undefined)
        timer = setTimeout(() => waiter.reject(new Error("Timed out waiting for a session")), timeout)
    })
  }

  async #return(slot, reuse) {
    const vm = slot.vm
    // Disconnect before the first await. Calls already dispatched use
    // the worker's normal transport and finish before the rewind.
    slot.gate.worker = null
    slot.gate = null
    if (this.#closed) return
    let restored = false
    try {
      if (reuse && !vm.closed) {
        await vm.rewind()
        restored = true
        this.#offer(slot)
      }
    } finally {
      if (!restored) {
        await vm.abort()
        slot.vm = null
        if (!this.#closed) this.#fill(slot)
      }
    }
  }

  async acquire({timeout_ms, signal} = {}) {
    const slot = await this.#take(timeout_ms, signal)
    if (this.#closed) throw new Error("Session pool closed")
    if (signal?.aborted) {
      this.#offer(slot)
      throw signal.reason
    }
    if (!slot.vm) {
      const error = slot.error
      this.#fill(slot)
      throw error
    }
    slot.gate = {}
    try {
      const view = slot.vm[checkout](slot.gate)
      return new Session(token, view, reuse => this.#return(slot, reuse))
    } catch (error) {
      await this.#return(slot, false)
      throw error
    }
  }

  async run(fn, {signal, timeout_ms} = {}) {
    if (typeof fn !== "function") throw new TypeError("Supply a session callback")
    const session = await this.acquire({signal, timeout_ms})
    let cancel, completed = false
    try {
      signal?.throwIfAborted()
      const work = fn(session.vm)
      if (!signal) {
        const result = await work
        completed = true
        return result
      }
      const cancelled = new Promise((_, reject) => {
        cancel = () => reject(signal.reason)
        if (signal.aborted) cancel()
        else signal.addEventListener("abort", cancel, {once:true})
      })
      const result = await Promise.race([work, cancelled])
      signal.throwIfAborted()
      completed = true
      return result
    } finally {
      if (cancel) signal.removeEventListener("abort", cancel)
      if (completed && !session.closed) await session.close()
      else await session.discard()
    }
  }

  close() {
    if (!this.#closing) {
      this.#closed = true
      this.#idle.length = 0
      for (const waiter of this.#waiting) waiter.reject(new Error("Session pool closed"))
      this.#closing = Promise.all(this.#slots.map(async slot => {
        if (slot.gate) slot.gate.worker = null
        // A probe might be waiting on external work. Shut down the VM
        // independently of the callback. A pending launch sees #closed.
        if (slot.vm) await slot.vm.abort()
        else await slot.ready?.catch(() => {})
      })).then(() => { this.#seed.close() })
    }
    return this.#closing
  }
  [Symbol.asyncDispose]() { return this.close() }
}

export function openSessions(seed, {size = 1, probe = ":", ...extra} = {}) {
  if (!Number.isInteger(size) || size < 1 || size > 256)
    throw new RangeError("Use 1–256 session workers")
  if (Object.keys(extra).length || !(probe === null || typeof probe === "function" ||
      typeof probe === "string" && probe && !probe.includes("\0")))
    throw new TypeError("Use a nonempty command, a probe function or null")
  return new Sessions(token, seed, size, probe)[start]()
}
