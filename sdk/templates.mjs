// The optional Node-API bridge supports shared RPC and descriptor transfer.
// Linux file templates and pipe control need only built-in modules.
import { closeSync, constants, existsSync, fchmodSync, fstatSync, openSync, unlinkSync, writeSync } from "node:fs"
import { createRequire } from "node:module"
import { fileURLToPath } from "node:url"
import { randomBytes } from "node:crypto"
import { Mailbox } from "./rpc.mjs"
import { openSessions, worker } from "./sessions.mjs"
import { Artifact, borrowArtifact, dropArtifact, receivedArtifact } from "./artifacts.mjs"

const mac = process.platform === "darwin"
const addon = fileURLToPath(new URL("../build/bbtemplates.node", import.meta.url))
const bridge = existsSync(addon) ? createRequire(import.meta.url)(addon) : null
const state = fileURLToPath(new URL("../state", import.meta.url))
const { O_RDONLY, O_NOFOLLOW, O_DIRECTORY, O_NONBLOCK } = constants
const token = Symbol()
export const inherited = Symbol("template descriptors")
export const finishTrace = Symbol("finish working set trace")

function release(files) {
  for (const fd of files.splice(0)) closeSync(fd)
}
function drop(record) {
  if (!--record.refs) release(record.files)
}
const cleanup = new FinalizationRegistry(drop)

export class Template {
  #record
  #plan
  #open
  #storage
  constructor(key, files, storage, open, record, plan) {
    if (key !== token) throw new TypeError("Use vm.template() to create a template")
    this.#record = record ?? {files, refs:0}
    this.#record.refs++
    this.#open = open
    this.#storage = storage
    cleanup.register(this, this.#record, this)
    if (plan) this.#attach(plan)
  }
  #attach(plan) {
    this.#plan = plan
    plan.refs++
    cleanup.register(this, plan, this)
  }
  get storage() { return this.#storage }
  get [inherited]() { return this.#record.files }
  get trainedPages() { return this.#plan?.pages ?? 0 }
  get closed() { return !this.#record }
  async branch() { return this.#start(false) }
  // A session worker is marked and rewound many times. Share its RAM.
  async [worker]() { return this.#start(true) }
  async #start(reuse) {
    if (this.closed) throw new Error("Template closed")
    // spawn inherits the descriptors synchronously, before open waits for
    // readiness. The parent can close the template while the child boots.
    return this.#open({files:this.#record.files, storage:this.#storage, plan:this.#plan?.files[0], reuse})
  }
  async trained(exercise, {precise = true, ...extra} = {}) {
    if (this.closed) throw new Error("Template closed")
    if (typeof exercise !== "function" || typeof precise !== "boolean" || Object.keys(extra).length)
      throw new TypeError("Supply a training function and an optional boolean precise")
    if (mac || !bridge?.offerPlan) throw new Error("Training requires Linux and make node-templates")
    // Take the image reference before starting the callback. Do not copy
    // the old plan when retraining a template. Only the image is shared.
    const next = new Template(token, null, this.#storage, this.#open, this.#record)
    try {
      const trial = await next.#open({files:next.#record.files,storage:next.#storage,trace:precise})
      try {
        const result = await exercise(trial)
        if (result === false || result?.ok === false) throw new Error("Template exercise failed")
        next.#attach(await trial[finishTrace]())
      } finally {
        if (next.#plan) await trial.close()
        else await trial.abort()
      }
      return next
    } catch (error) {
      next.close()
      throw error
    }
  }
  async sessions(options) {
    if (this.closed) throw new Error("Template closed")
    // Keep a private reference for replacement workers. The caller can
    // close its own template as soon as the pool is requested.
    const seed = new Template(token, null, this.#storage, this.#open, this.#record, this.#plan)
    try { return await openSessions(seed, options) }
    catch (error) { seed.close(); throw error }
  }
  close() {
    if (this.closed) return
    cleanup.unregister(this)
    if (this.#plan) drop(this.#plan)
    drop(this.#record)
    this.#record = null
    this.#open = null
  }
  [Symbol.dispose]() { this.close() }
  async [Symbol.asyncDispose]() { this.close() }
}

function privateFile(fd, directory = false) {
  const stat = fstatSync(fd)
  if (!(directory ? stat.isDirectory() : stat.isFile()) || !process.geteuid() ||
      stat.uid !== process.geteuid() || (stat.mode & 0o077))
    throw new Error("Expected private state owned by the unprivileged user")
  return stat
}

async function fileImage(send, fields) {
  const name = randomBytes(16).toString("hex")
  const directory = openSync(state, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
  const files = []
  try {
    privateFile(directory, true)
    const path = "/proc/self/fd/" + directory + "/.saving-" + name
    await send("stage", {...fields, name, durable:false, incremental:true})
    try {
      files.push(openSync(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK))
      if (privateFile(files[0]).nlink !== 1) throw new Error("Unexpected links to staged template")
      fchmodSync(files[0], 0o400)
    } finally { unlinkSync(path) }
    if (privateFile(files[0]).nlink) throw new Error("Template is still linked")
    return files
  } catch (error) {
    release(files)
    throw error
  } finally { closeSync(directory) }
}

export class TemplateChannel {
  #socket = []
  #seed = []
  mailbox
  get available() { return this.#socket.length !== 0 }

  // Keep the child half only until spawn returns, also on launch failure.
  launch(options, env, start) {
    const stdio = ["pipe", "pipe", "inherit"]
    const pass = fd => stdio.push(fd) - 1
    let remote, shared
    try {
      const {transport = "pipe", spinUs = 0, burstUs = 0} = options
      if (!["shared","pipe"].includes(transport) ||
          ![spinUs, burstUs].every(v => Number.isInteger(v) && v >= 0 && v <= 128) ||
          ((spinUs || burstUs) && transport !== "shared"))
        throw new TypeError("Use pipe or shared transport with 0–128 µs shared polling budgets")
      if (transport === "shared") {
        if (mac || !bridge?.channel) throw new Error("Shared RPC requires Linux and make node-templates")
        if (burstUs) {
          if ((options.cpus ?? 1) !== 1 || options.volume || options.docker || options.kernel)
            throw new TypeError("burstUs needs a single-vCPU compact agent without a volume")
          env.BLOODBOX_BURST_US = String(burstUs)
        }
        this.mailbox = new Mailbox(bridge, spinUs)
        shared = this.mailbox.fd
        stdio[0] = this.mailbox.input
        env.BLOODBOX_SHM_FD = String(pass(shared))
      }
      if (bridge && (!mac || options.checkpoints)) {
        const [local, child] = bridge.pair()
        this.#socket.push(local)
        remote = child
        env[mac ? "BLOODBOX_TEMPLATE_CHAN_FD" : "BLOODBOX_TEMPLATE_CHANNEL"] = String(pass(remote))
      }
      const {seedable = false} = options
      if (typeof seedable !== "boolean") throw new TypeError("seedable must be a boolean")
      if (seedable) {
        if (mac || options.snapshot != null || options[inherited] || options.volume ||
            options.sparseRam || options.pagePolicy === "huge")
          throw new TypeError("Use a fresh Linux agent without volumes, sparse slots or forced huge pages")
        if (!this.available) throw new Error("Run make node-templates for in-place sealing")
        this.#seed = bridge.memory()
        env.BLOODBOX_SEED_RAM_FD = String(pass(this.#seed[0]))
      }
      const seed = options[inherited]
      if (seed && !mac) {
        env[seed.storage === "file" ? "BLOODBOX_TEMPLATE_FILE_FD" : "BLOODBOX_TEMPLATE_FD"] =
          String(pass(seed.files[0]))
        if (seed.storage === "pending") env.BLOODBOX_TEMPLATE_WAIT = "1"
        if (seed.trace !== undefined) {
          if (options.prefetch === false) throw new Error("Training requires prefetch")
          env.BLOODBOX_TRACE = seed.trace ? "precise" : "coarse"
        } else if (seed.plan !== undefined) env.BLOODBOX_PLAN_FD = String(pass(seed.plan))
      }
      return start(stdio, seed && mac ? seed.files?.map(pass) ?? ["-"] : null)
    } catch (error) {
      this.close()
      throw error
    } finally {
      if (remote != null) closeSync(remote)
      if (shared != null) closeSync(shared)
      if (typeof stdio[0] === "number") closeSync(stdio[0])
    }
  }

  discardSeed() { release(this.#seed) }
  // To a macOS controller that was launched before its template existed.
  give(files) { bridge.give(this.#socket[0], ...files) }
  // To a Linux controller that inherited a template which is now complete.
  ready() { writeSync(this.#socket[0], "S") }
  prepareInput(data, limit) {
    if (!this.available || !bridge?.input) throw new Error("Bulk transfers require Linux and make node-templates")
    if (data instanceof Artifact) {
      const file = borrowArtifact(data)
      if (file.size <= limit) return file
      dropArtifact(file)
      throw new RangeError("Input exceeds max_bytes")
    }
    if (typeof data !== "string" && !(data instanceof Uint8Array))
      throw new TypeError("Expected text, bytes or a sealed artifact")
    const size = typeof data === "string" ? Buffer.byteLength(data) : data.byteLength
    if (size > limit) throw new RangeError("Input exceeds max_bytes")
    const buf = typeof data === "string" ? Buffer.from(data) :
      Buffer.from(data.buffer,data.byteOffset,data.byteLength)
    const [fd] = bridge.input(buf)
    return {fd,size,refs:1}
  }
  async upload(file, send) {
    bridge.offerInput(this.#socket[0],file.fd)
    const reply = await send()
    if (reply.size_bytes !== file.size) throw new Error("Incomplete bulk upload")
    return reply
  }
  async download(limit, send) {
    if (!this.available || !bridge?.offerOutput)
      throw new Error("Bulk transfers require Linux and make node-templates")
    const files = bridge.memory()
    try {
      bridge.offerOutput(this.#socket[0],files[0])
      const {size_bytes:size} = await send()
      if (!Number.isInteger(size) || size < 0 || size > limit || !bridge.sealed(files[0]) ||
          fstatSync(files[0]).size !== size) throw new Error("Invalid or incomplete bulk download")
      return receivedArtifact(files[0],size)
    } catch (error) {
      release(files)
      throw error
    }
  }
  async plan(send) {
    if (!this.available || !bridge?.offerPlan) throw new Error("Missing working set channel")
    const files = bridge.memory()
    try {
      bridge.offerPlan(this.#socket[0],files[0])
      const {hint_pages:pages} = await send()
      if (!Number.isSafeInteger(pages) || pages <= 0 || !bridge.sealed(files[0]))
        throw new Error("Invalid page plan")
      return {files,pages,refs:0}
    } catch (error) {
      release(files)
      throw error
    }
  }
  close() {
    this.mailbox?.close()
    this.discardSeed()
    release(this.#socket)
  }

  async seal(send, open) {
    if (!this.#seed.length) throw new Error("Use the initial boot of a seedable Linux VM")
    let reply
    try { reply = await send("seal_template", {}) }
    catch (error) {
      if (error.result?.running === false) this.discardSeed()
      throw error
    }
    if (!this.#seed.length || reply.snapshot_method !== "sealed" || reply.ram_written_bytes !== 0 ||
        !bridge.sealed(this.#seed[0])) {
      this.discardSeed()
      throw new Error("Controller failed to seal guest RAM")
    }
    const files = this.#seed
    this.#seed = []
    return new Template(token, files, "memory", open)
  }

  // Start a branch on an empty template and fill it at the same time.
  async fork(send, start, layered) {
    const files = bridge.memory()
    let child
    try {
      child = start({files, storage:"pending"})
      bridge.offer(this.#socket[0], files[0])
      await send("template", {layered})
      if (!bridge.sealed(files[0])) throw new Error("Unsealed memory template")
      return child
    } catch (error) {
      await child?.abort(error)
      throw error
    } finally { release(files) }
  }

  async capture(send, open, options, system, hasVolume, capabilities) {
    const {storage = mac || hasVolume || !this.available ? "file" : "memory",
           warmup, warmup_op = "exec", precise = true, timeout_ms = 10000, ...extra} = options
    if (Object.keys(extra).length || !["file","memory"].includes(storage) ||
        (warmup != null && (mac || system || typeof warmup !== "string" ||
          !warmup || warmup.includes("\0") || Buffer.byteLength(warmup) > 65535)) ||
        !["exec","python","javascript","shell"].includes(warmup_op) ||
        typeof precise !== "boolean" || !Number.isInteger(timeout_ms) || timeout_ms < 1 || timeout_ms > 120000)
      throw new TypeError("Invalid template options")
    const fields = {warmup:warmup ?? "", warmup_op, timeout_ms, precise}
    if (mac) {
      if (storage !== "file" || !this.available)
        throw new Error("Use checkpoints:true and make node-templates for private file templates")
      const info = capabilities ?? await send("info", {})
      if (info.templates !== true) throw new Error("Controller does not support private templates")
      const r = await send("template", {})
      try {
        return new Template(token, bridge.take(this.#socket[0], r.fd_count), "file", open)
      } catch (error) {
        // A stale datagram must never become the next template.
        this.close()
        throw error
      }
    }
    if (storage === "file") return new Template(token, await fileImage(send, fields), storage, open)
    if (!this.available) throw new Error("Run make node-templates for memory templates")
    const files = bridge.memory()
    try {
      bridge.offer(this.#socket[0], files[0])
      await send("template", fields)
      if (!bridge.sealed(files[0])) throw new Error("Unsealed memory template")
      return new Template(token, files, storage, open)
    } catch (error) {
      release(files)
      throw error
    }
  }
}
