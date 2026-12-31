// Dependency-free client for local agents using Node or Bun. The child
// controls exactly one VM. No daemon, shell wrapper or host command fallback.
import { spawn } from "node:child_process"
import { randomBytes, randomUUID } from "node:crypto"
import { fileURLToPath } from "node:url"
import { resolve } from "node:path"
import { setTimeout as sleep } from "node:timers/promises"
import { guestRequest } from "./guest-http.mjs"
import { createInterface } from "node:readline"
import { TemplateChannel, inherited, finishTrace } from "./templates.mjs"
import { checkout } from "./sessions.mjs"
import { dropArtifact } from "./artifacts.mjs"
export { Artifact } from "./artifacts.mjs"
export { Sessions, Session } from "./sessions.mjs"
import { compact, binary, batch } from "./rpc.mjs"
export { Template } from "./templates.mjs"

const systemGuest = Symbol("systemGuest")
const rawReply = Symbol("rawReply")
const unpack = value => Buffer.isBuffer(value) ? value : Buffer.from(value,"base64")
const exclusive = Symbol("exclusive")
const checkCapture = Symbol("checkCapture")
const checkSteps = Symbol("checkSteps")
const checkCells = Symbol("checkCells")
const cellOps = new Set(["shell", "python", "javascript"])
const ptyOps = new Set(["term_open", "term_io", "term_close"])
const loopbackOps = new Set(["wait_port", "tcp", "connect", "stream", "disconnect", "connections"])
const checkLoopback = Symbol("checkLoopback")
const jobOps = new Set(["jobs","job_start","job_poll","job_pause","job_resume","job_stop","advance"])
const checkJobs = Symbol("checkJobs")
const savepointOps = new Set(["savepoint", "rollback", "release"])
const reserved = new Set(["mark","rewind","unmark","stop","boot","restore","power_cycle",
                          "park","pause","resume","stage","trace_finish","tune","seal_template"])
const hasSavepoints = Symbol("hasSavepoints")
const needsCells = (op, args) => cellOps.has(op) || op === "cell_close" ||
  (op === "trial" && cellOps.has(args.language)) ||
  (op === "run_steps" && Array.isArray(args.steps) &&
    args.steps.some(s => cellOps.has(s?.op) || s?.op === "cell_close"))
const root = fileURLToPath(new URL("../", import.meta.url))
const mac = process.platform === "darwin"
const maxFrame = 1 << 20
const maxPending = 256
const wrongBootState = 3 // see host/machine.blood
const spareTime = 30000
const namePattern = /^[A-Za-z0-9_-]{1,48}$/
const identifier = value => {
  if (typeof value !== "string" || !namePattern.test(value)) throw new TypeError("Invalid bloodbox name")
  return value
}

export class ToolError extends Error {
  constructor(op, result) {
    super(op + ": " + (result.error || result.stderr || "exit " + result.code))
    this.name = "ToolError"
    this.op = op
    this.result = result
  }
}

function launch(image, options, templates) {
  const { snapshot, workspace, volume, docker, kernel, sparseRam, cpus = 1, memory, disk, checkpoints,
          prefetch = true, observe = true, pagePolicy = "auto", diskMode = "auto", clock, pageReporting,
          ramReadahead, restore = "auto", boot = "auto", mitigations = "auto", allowHosts, limits,
          remember = false } = options
  identifier(image)
  if (!["auto", "memory", "file"].includes(diskMode) || (diskMode !== "auto" && !volume))
    throw new TypeError("Use diskMode auto, or memory/file with a Linux volume")
  if (allowHosts !== undefined && (mac || docker || options[systemGuest] || !Array.isArray(allowHosts) ||
      !allowHosts.length || !allowHosts.every(h => typeof h === "string" && h)))
    throw new TypeError("allowHosts requires host names and an ordinary Linux agent")
  if (!(typeof remember === "boolean" || (Number.isInteger(remember) && remember >= 1 && remember <= 1 << 20)))
    throw new TypeError("remember takes a boolean or a limit in MiB")
  if (remember && (mac || snapshot != null || options[inherited] || options.seedable || options[systemGuest] || docker || volume))
    throw new TypeError("remember requires a new Linux agent VM without a snapshot or disk")
  const scope = limits === undefined ? [] : scoped(limits)
  if (!["auto","off"].includes(mitigations) ||
      (mitigations === "off" && (mac || kernel || options[systemGuest] || (snapshot != null))))
    throw new TypeError("mitigations takes auto, or off for a new Linux VM with the compact kernel")
  const env = Object.create(null)
  if (!["undefined", "boolean"].includes(typeof ramReadahead) ||
      (ramReadahead && (mac || options[systemGuest] || !prefetch || pagePolicy === "huge")))
    throw new TypeError("RAM read-ahead requires a Linux agent with prefetch and auto or small pages")
  const args = ["serve"]
  let binary
  if (pageReporting != null) {
    if (typeof pageReporting !== "boolean" || mac || !(kernel || options[systemGuest]))
      throw new TypeError("pageReporting requires a boolean and a Linux Virtio balloon")
    env.BLOODBOX_PAGE_REPORTING = pageReporting ? "1" : "0"
  }
  if (mac) {
    if (clock !== undefined || sparseRam != null || kernel != null || workspace || volume || pagePolicy !== "auto" || restore !== "auto" || boot !== "auto" || !prefetch || !observe)
      throw new TypeError("Linux-only configuration on macOS")
    if ((docker !== undefined && typeof docker !== "boolean") || Boolean(docker) !== (image === "docker"))
      throw new TypeError("Pair the docker image with docker:true to run an engine")
    if (docker) args.push("--docker")
    binary = "macos/build/bloodbox"
    if (process.env.BLOODBOX_HOME) env.BLOODBOX_HOME = process.env.BLOODBOX_HOME
    if (checkpoints && disk) throw new TypeError("Checkpoints require a disposable Mac disk")
    if (checkpoints) args.push("--checkpoints")
    if (options[inherited]) {
      if (!checkpoints || snapshot != null || disk) throw new TypeError("Invalid native template boot")
    } else if (snapshot != null) {
      if (disk || memory != null || cpus !== 1) throw new TypeError("A Mac snapshot fixes memory, CPU and disk")
      if (snapshot === true) args.push("--snapshot")
      else args.push("--from", identifier(snapshot))
    } else {
      args.push("--mem", String(memory ?? (docker ? 1024 : 256)), "--cpus", String(cpus))
      if (disk) args.push("--disk", resolve(disk))
    }
  } else if (process.platform === "linux") {
    if (disk || checkpoints === false) throw new TypeError("Linux has built-in checkpoints and uses volume instead of disk")
    if (!["auto","huge","small"].includes(pagePolicy)) throw new TypeError("Invalid page policy")
    binary = "build/bloodbox"
    args.push(image)
    if (snapshot != null) args.push(identifier(snapshot))
    if (sparseRam != null) {
      if (typeof sparseRam !== "boolean") throw new TypeError("sparseRam must be a boolean")
      env.BLOODBOX_SPARSE_RAM = sparseRam ? "1" : "0"
    }
    if (options[systemGuest]) {
      env.BLOODBOX_SYSTEM = "1"
      env.BLOODBOX_BOOT_ARGS = options.bootArgs
      env.BLOODBOX_BOOT_CONSOLE = options.console
      if (options.port) env.BLOODBOX_SYSTEM_PORT = options.port
      env.BLOODBOX_DRIVES = options.drives.join(",")
    }
    if (kernel != null) {
      if (docker || (memory ?? 512) < 256) throw new TypeError("Stock kernels require 256 MiB or more and no engine")
      env.BLOODBOX_KERNEL = identifier(kernel)
    }
    const size = memory ?? (docker ? 1024 : kernel ? 512 : 64)
    env.BLOODBOX_MEMORY_MIB = String(size)
    // Under a tight memory limit, memory prepared for nothing could stop the VM.
    if (ramReadahead === false || (ramReadahead === undefined && limits?.memory < size))
      env.BLOODBOX_RAM_READAHEAD = "0"
    env.BLOODBOX_CPUS = String(cpus)
    env.BLOODBOX_PAGE_MODE = pagePolicy
    if (!["auto","copy","shared"].includes(restore)) throw new TypeError("Invalid restore policy")
    if (!["auto","lean","cold"].includes(boot)) throw new TypeError("Invalid boot policy")
    if (boot !== "auto") env.BLOODBOX_BOOT = boot
    if (mitigations !== "auto") env.BLOODBOX_MITIGATIONS = mitigations
    if (restore !== "auto") env.BLOODBOX_RESTORE = restore
    else if (options[inherited]?.reuse) env.BLOODBOX_RESTORE = "shared"
    if (clock !== undefined && clock !== "active" && clock !== "wall") throw new TypeError("Invalid clock policy")
    env.BLOODBOX_CLOCK = clock ?? "active"
    if (!prefetch) env.BLOODBOX_PREFETCH = "0"
    if (typeof observe !== "boolean") throw new TypeError("observe must be a boolean")
    if (!observe) env.BLOODBOX_OBSERVE = "0"
    if (workspace != null) env.BLOODBOX_WORKSPACE = identifier(workspace)
    if (volume != null) env.BLOODBOX_VOLUME = identifier(volume)
    if (diskMode !== "auto") env.BLOODBOX_DISK_MODE = diskMode
    if (remember) {
      // Everything else that shapes the VM is known to the controller.
      env.BLOODBOX_REMEMBER = JSON.stringify([[...allowHosts ?? []].sort(), env.BLOODBOX_CLOCK])
      if (remember !== true) env.BLOODBOX_REMEMBER_MIB = String(remember)
    }
    if (docker) {
      if (image !== "docker" || docker !== true) throw new TypeError("Docker requires the docker image")
      env.BLOODBOX_DOCKER = "1"
    }
  } else {
    throw new Error("bloodbox requires Linux KVM or Apple Silicon macOS")
  }
  return templates.launch(options, env, (stdio, files) => {
    if (files) args.push("--from-template", files.join(","))
    if (mac) args.push(image)
    const command = [...scope, scope.length ? binary : resolve(root, binary), ...args]
    if (scope.length) {
      for (const name of ["PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"])
        if (process.env[name] !== undefined) env[name] = process.env[name]
    }
    if (allowHosts !== undefined) {
      // The launcher starts the proxy, then becomes the controller itself.
      const allow = allowHosts.flatMap(host => ["--allow", host])
      env.PATH = process.env.PATH
      return spawn("python3", ["-I", "-S", "sdk/egress.py", ...allow, "--", ...command], { cwd:root, env, stdio })
    }
    return spawn(command[0], command.slice(1), { cwd:root, env, stdio })
  })
}

// Host limits for the whole VM process. systemd-run execs the command, so
// its process ID, descriptors and exit status stay the same.
function scoped(limits) {
  if (mac || limits === null || typeof limits !== "object") throw new TypeError("limits requires Linux and an object")
  const { cpus, memory, ...rest } = limits
  if (Object.keys(rest).length || (cpus === undefined && memory === undefined) ||
      (cpus !== undefined && !(typeof cpus === "number" && cpus >= 0.01 && cpus <= 1024)) ||
      (memory !== undefined && !(Number.isInteger(memory) && memory >= 32 && memory <= 1 << 24)))
    throw new TypeError("limits takes cpus as host CPUs and memory as at least 32 MiB")
  const args = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
  if (cpus !== undefined) args.push("-p", `CPUQuota=${Math.max(1, Math.round(cpus * 100))}%`)
  if (memory !== undefined) args.push("-p", `MemoryMax=${memory}M`, "-p", "MemorySwapMax=0")
  return [...args, "--"]
}

// Capture configuration only. A long-lived template must not retain
// the source controller, any pending requests or its process handles.
function branching(image, options) {
  const config = mac ? {checkpoints:true, docker:options.docker} : {...options, snapshot:undefined, seedable:false, remember:false}
  const first = config[systemGuest] ? config.volume : image
  return seed => [first, {...config, burstUs:seed.trace === undefined ? config.burstUs : 0, [inherited]:seed}]
}
function opener(Controller, image, options) {
  const branch = branching(image, options)
  return seed => Controller.open(...branch(seed))
}

function frame(op, fields, shared = false) {
  if (!fields || typeof fields !== "object" || Object.hasOwn(fields, "op"))
    throw new TypeError("Provide the operation only once")
  const { signal, ...args } = fields
  signal?.throwIfAborted()
  if (shared) {
    if (args[rawReply]) return {op, bytes:binary(op,args), signal}
    const bytes = compact(op, args)
    if (bytes) return {op, bytes, signal}
  }
  if (args.stdin instanceof Uint8Array) {
    args.stdin = Buffer.from(args.stdin).toString("base64")
    args.stdin_base64 = true
  }
  if (mac) {
    if (["pause","resume"].includes(op))
      throw new TypeError(`${op} requires the Linux backend`)
    if (args.remember) throw new TypeError("remember requires the Linux backend")
    if ((!cellOps.has(op) && !["exec","exec_many","run_steps","trial"].includes(op) && args.capture && args.capture !== "head") ||
        args.durable === false || args.incremental != null || args.warmup != null)
      throw new TypeError("Unsupported option on macOS")
    if (op === "edit") { args.new = args.data; delete args.data }
    if ((op === "read" || op === "write") && args.base64) args.encoding = "base64"
    if (op === "exec" || op === "trial" || op === "tcp" || cellOps.has(op)) { args.timeout_ms ??= 10000; args.limit ??= 16384 }
    if (op === "term_open" || op === "term_io" || op === "stream") { args.wait_ms ??= 25; args.limit ??= 16384 }
  }
  const bytes = Buffer.from(JSON.stringify({ op, ...args }) + "\n")
  if (bytes.length > maxFrame + 1) throw new RangeError("Control request exceeds 1 MiB")
  return { op, bytes, signal,
    checkSteps:mac && op === "run_steps",
    checkCells:mac && needsCells(op, args),
    checkCapture:mac && (op === "exec" || op === "trial") && args.capture !== undefined && args.capture !== "head" }
}

function normalize(op, data) {
  if (!mac) return data
  data.code ??= data.ok ? 0 : 1
  if (op === "exec" || op === "trial" || cellOps.has(op) || ptyOps.has(op) || loopbackOps.has(op))
    data.ok = data.ok && data.code === 0
  if (op === "job_poll" || op === "job_stop")
    data.ok = data.ok && (data.code === 0 || (op === "job_stop" && data.code === 137))
  if (loopbackOps.has(op)) data.timed_out ??= false
  if (op === "read" && data.ok) {
    data.stdout = data.content
    data.stdout_truncated = data.truncated
  }
  if (op === "info" && data.ok) data.stdout = JSON.stringify(data)
  data.stdout ??= ""
  data.stderr ??= ""
  return data
}

export class Job {
  #vm
  #closed = false
  constructor(vm, slot) {
    if (!Number.isInteger(slot) || slot < 1 || slot > 8) throw new RangeError("Invalid job slot")
    this.#vm = vm
    this.slot = slot
  }
  async poll(options = {}) {
    if (this.#closed) throw new Error("Closed job handle")
    return this.#vm.call("job_poll", {wait_ms: 0, ...options, slot: this.slot})
  }
  async wait({timeout_ms = 10000, ...options} = {}) {
    const r = await this.poll({...options, wait_ms: timeout_ms})
    if (r.running) throw new DOMException(`Job ${this.slot} still running`, "TimeoutError")
    return r
  }
  async pause({timeout_ms = 5000, signal} = {}) {
    if (this.#closed) throw new Error("Closed job handle")
    return this.#vm.checked("job_pause", {slot: this.slot, timeout_ms, signal})
  }
  async resume({signal} = {}) {
    if (this.#closed) throw new Error("Closed job handle")
    return this.#vm.checked("job_resume", {slot: this.slot, signal})
  }
  async stop(options = {}) {
    if (this.#closed) return
    const r = await this.#vm.call("job_stop", {...options, slot: this.slot})
    if (r.running === false) this.#closed = true
    return r
  }
  async [Symbol.asyncDispose]() { await this.stop() }
}

function result(op, r) {
  if (!r.ok) throw new ToolError(op, r)
  return r
}

function validTicket(value) {
  if (!Number.isInteger(value) || value <= 0 || value > 2147483647)
    throw new TypeError("Expected a positive savepoint ticket")
  return value
}

function commandFields(command) {
  if (typeof command === "string") return {cmd: command}
  if (!Array.isArray(command) || !command.length || !command.every(s => typeof s === "string"))
    throw new TypeError("Provide a shell command or argument list")
  return {argv: command}
}

function stepFields(command) {
  if (!command || typeof command !== "object" || Array.isArray(command)) return commandFields(command)
  const {argv, cmd, env, cwd, stdin, ...rest} = command
  if (Object.keys(rest).length || (argv === undefined) === (cmd === undefined) ||
      (argv !== undefined && !Array.isArray(argv)) || (cmd !== undefined && typeof cmd !== "string"))
    throw new TypeError("Specify cmd or argv and optionally cwd, env and stdin")
  const fields = {...commandFields(argv ?? cmd), env, cwd, stdin}
  if (stdin instanceof Uint8Array) {
    fields.stdin = Buffer.from(stdin).toString("base64")
    fields.stdin_base64 = true
  }
  return fields
}

function toolStep(step) {
  if (!step || typeof step !== "object" || typeof step.op !== "string")
    throw new TypeError("Each step requires an op")
  const {op, ...fields} = step
  if (op === "exec") return {op, ...stepFields(fields)}
  const allowed = {read:["path", "offset"], write:["path","data"], python:["source","forked"],
                   javascript:["source"], shell:["source","forked"], cell_close:[]}
  if (!Object.hasOwn(allowed, op) || Object.keys(fields).some(k => !allowed[op].includes(k)))
    throw new TypeError("Invalid step or unsupported step fields")
  if (op === "write") {
    if (fields.data instanceof Uint8Array) {
      fields.data = Buffer.from(fields.data).toString("base64")
      fields.base64 = true
    } else if (typeof fields.data !== "string") throw new TypeError("Write requires data")
  }
  return {op, ...fields}
}

function range(value, min, max, field) {
  if (!Number.isInteger(value) || value < min || value > max)
    throw new RangeError(field + " must be an integer in " + min + ".." + max)
  return value
}

function transfer(op, path, {max_bytes = 64<<20, signal, ...extra} = {}) {
  if (typeof path !== "string" || !path || path.includes("\0") || Buffer.byteLength(path) > 4095 ||
      Buffer.from(path).toString() !== path || Object.keys(extra).length)
    throw new TypeError("Use a workspace path, max_bytes and optional signal")
  range(max_bytes,1,1<<30,"max_bytes")
  return {packet:frame(op,{path,max_bytes,signal}),limit:max_bytes}
}

const maxStream = 262144
const maxConnection = 281474976710655

async function pump(call, id, stdin, {limit = 65536, wait_ms = 25, receive = true, shutdown = false, signal} = {}) {
  range(limit,1,maxStream,"limit")
  range(wait_ms,0,120000,"wait_ms")
  const data = raw(stdin)
  if (data.length > maxStream) throw new RangeError("Send at most 256 KiB per poll")
  if (typeof receive !== "boolean" || typeof shutdown !== "boolean") throw new TypeError("Use boolean flags")
  const r = await call("stream", {connection:id,stdin:data,base64:true,limit,wait_ms,receive,shutdown,signal,[rawReply]:true})
  if (!r.ok) {
    if (r.stderr) r.stderr = Buffer.from(r.stderr,"base64").toString("utf8")
    throw new ToolError("stream",r)
  }
  return {data:unpack(r.stdout), accepted:r.input_bytes, readEOF:r.read_eof, writeClosed:r.write_closed}
}

export class StreamTimeout extends Error {
  constructor(sent = 0, partial = Buffer.alloc(0)) {
    super("Guest stream timed out")
    this.name = "StreamTimeout"
    this.sent = sent
    this.partial = partial
  }
}

export class Connection {
  #vm
  constructor(vm, id) {
    this.#vm = vm
    this.id = range(id,1,maxConnection,"connection")
  }
  io(data = "", options = {}) {
    return pump(this.#vm.call.bind(this.#vm),this.id,data,options)
  }
  async sendAll(data, {timeout_ms = 10000, signal} = {}) {
    const bytes = raw(data)
    const end = performance.now() + range(timeout_ms,1,120000,"timeout_ms")
    return this.#vm[exclusive](async (call, submit) => {
      if (mac) await this.#vm[checkLoopback](submit)
      let sent = 0
      while (sent < bytes.length) {
        const wait_ms = Math.ceil(end - performance.now())
        if (wait_ms <= 0) throw new StreamTimeout(sent)
        const r = await pump(call,this.id,bytes.subarray(sent,sent+maxStream),{wait_ms,receive:false,signal})
        sent += r.accepted
      }
      return sent
    })
  }
  async recv(size = 65536, {timeout_ms = 10000,signal} = {}) {
    range(size,1,maxStream,"size")
    const r = await this.io("",{limit:size,wait_ms:range(timeout_ms,1,120000,"timeout_ms"),signal})
    if (!r.data.length && !r.readEOF) throw new StreamTimeout()
    return r.data
  }
  async readExactly(size, {timeout_ms = 10000,signal} = {}) {
    range(size,0,64 << 20,"size")
    const end = performance.now() + range(timeout_ms,1,120000,"timeout_ms")
    return this.#vm[exclusive](async (call, submit) => {
      if (mac) await this.#vm[checkLoopback](submit)
      const buf = Buffer.alloc(size)
      let n = 0
      while (n < size) {
        const wait_ms = Math.ceil(end - performance.now())
        if (wait_ms <= 0) throw new StreamTimeout(0,buf.subarray(0,n))
        const r = await pump(call,this.id,"",{limit:Math.min(size-n,maxStream),wait_ms,signal})
        buf.set(r.data,n)
        n += r.data.length
        if (r.readEOF && n < size)
          throw Object.assign(new Error("Incomplete guest stream"), {partial:buf.subarray(0,n),expected:size-n})
      }
      return buf
    })
  }
  shutdownWrite({signal} = {}) { return this.io("",{wait_ms:0,receive:false,shutdown:true,signal}) }
  async close() {
    if (!this.#vm.closed) await this.#vm.checked("disconnect",{connection:this.id})
  }
  async [Symbol.asyncDispose]() { await this.close() }
}

function processChunk(r = {running:true, stdout:"", stderr:""}) {
  const stdoutEOF = Boolean(r.stdout_eof), stderrEOF = Boolean(r.stderr_eof)
  return {
    stdout:unpack(r.stdout), stderr:unpack(r.stderr),
    accepted:r.input_bytes ?? 0, code:r.running ? null : r.code,
    running:r.running, paused:Boolean(r.paused), stdinClosed:Boolean(r.stdin_closed),
    stdoutEOF, stderrEOF, done:!r.running && stdoutEOF && stderrEOF,
    outputPending:Boolean(r.output_pending)
  }
}

class ProcessError extends Error {
  constructor(message, partial) {
    super(message)
    this.name = new.target.name
    this.partial = partial
    this.accepted = partial.accepted
  }
}
export class ProcessTimeout extends ProcessError {}
export class ProcessPaused extends ProcessError {}
export class ProcessLimit extends ProcessError {}

export class Process {
  #vm
  constructor(vm, id, slot) {
    this.#vm = vm
    this.id = range(id,1,maxConnection,"process")
    this.slot = slot
  }
  async #io(call, stdin, {limit = 65536, wait_ms = 25, max_bytes, shutdown = false, readline = false, signal} = {}) {
    range(limit,1,maxStream,"limit")
    range(wait_ms,0,120000,"wait_ms")
    if (max_bytes !== undefined) range(max_bytes,0,1 << 30,"max_bytes")
    if (typeof shutdown !== "boolean" || typeof readline !== "boolean") throw new TypeError("Use boolean flags")
    const data = raw(stdin)
    if (data.length > maxStream) throw new RangeError("Send at most 256 KiB per process call")
    const r = await call("process_io", {process:this.id,stdin:data,base64:true,limit,wait_ms,max_bytes,shutdown,readline,signal,[rawReply]:true})
    if (!r.ok) {
      if (r.stderr) r.stderr = Buffer.from(r.stderr,"base64").toString("utf8")
      throw new ToolError("process_io", r)
    }
    this.slot = r.slot
    return processChunk(r)
  }
  io(data = "", options = {}) {
    return this.#io(this.#vm.call.bind(this.#vm),data,options)
  }
  async communicate(data = "", {timeout_ms = 10000, max_bytes = 8 << 20, signal} = {}) {
    const bytes = raw(data)
    const end = performance.now() + range(timeout_ms,1,120000,"timeout_ms")
    range(max_bytes,0,1 << 30,"max_bytes")
    return this.#vm[exclusive](async call => {
      const out = [], err = []
      let accepted = 0, size = 0, stalled = false, r = processChunk()
      const collected = () => ({...r, accepted, stdout:Buffer.concat(out), stderr:Buffer.concat(err)})
      for (;;) {
        const ms = Math.ceil(end - performance.now())
        if (ms <= 0) throw new ProcessTimeout("Guest process timed out", collected())
        const chunk = r.stdinClosed ? Buffer.alloc(0) : bytes.subarray(accepted,accepted+maxStream)
        const final = r.stdinClosed || accepted + chunk.length === bytes.length
        const wait_ms = final ? ms : Math.min(ms,stalled ? 20 : 0)
        r = await this.#io(call,chunk,{wait_ms,limit:maxStream,shutdown:final,max_bytes:max_bytes-size,signal})
        accepted += r.accepted
        if (r.stdout.length) out.push(r.stdout)
        if (r.stderr.length) err.push(r.stderr)
        size += r.stdout.length + r.stderr.length
        stalled = !(r.accepted || r.stdout.length || r.stderr.length)
        if (r.outputPending) throw new ProcessLimit("Guest process exceeded the combined output limit", collected())
        if (r.paused) throw new ProcessPaused("Guest process is paused", collected())
        if (r.done) return collected()
      }
    })
  }
  async signal(action, {timeout_ms = 5000, signal} = {}) {
    range(timeout_ms,1,120000,"timeout_ms")
    const r = await this.#vm.checked("process_signal", {process:this.id,action,timeout_ms,signal})
    this.slot = r.slot
    return processChunk(r)
  }
  pause(options) { return this.signal("pause",options) }
  resume(options) { return this.signal("resume",options) }
  kill(options) { return this.signal("kill",options) }
  terminate(options) { return this.signal("terminate",options) }
  interrupt(options) { return this.signal("interrupt",options) }
  async close() {
    if (!this.#vm.closed) await this.#vm.checked("process_close",{process:this.id})
  }
  async [Symbol.asyncDispose]() { await this.close() }
}

class Controller {
  #proc
  #lease
  #templates
  #captureChecked = !mac
  #trialChecked = !mac
  #stepsChecked = !mac
  #cellsChecked = !mac
  #ptyChecked = !mac
  #loopbackChecked = !mac
  #jobsChecked = !mac
  #savepointsChecked = !mac
  #spare
  async [hasSavepoints](submit) {
    if (!this.#savepointsChecked) {
      const info = result("info", await submit(frame("info", {})))
      this.#savepointsChecked = Number.isInteger(info.savepoint_depth)
    }
    return this.#savepointsChecked
  }
  #pending = []
  #closing = false
  #options
  #exited
  #failure
  #barrier
  #forks = new Set()
  #waiting = 0
  constructor(image = "alpine", options = {}) {
    this.image = image
    if (options[checkout]) {
      this.#lease = options[checkout]
      return
    }
    this.#templates = new TemplateChannel()
    this.#options = { ...options }
    delete this.#options[inherited]
    this.#proc = launch(image, options, this.#templates)
    this.#exited = new Promise(resolveExit => {
      this.#proc.on("error", err => this.#fail(err))
      this.#proc.on("close", (code, signal) => {
        this.#fail(new Error("bloodbox exited (" + (signal || code) + ")"))
        resolveExit()
      })
    })
    this.#proc.stdin?.on("error", err => this.#fail(err))
    const accept = line => {
      const current = this.#pending.shift()
      if (!current) { this.abort(new Error("Unsolicited bloodbox reply")); return }
      current.cleanup()
      try {
        const result = typeof line === "string" ? JSON.parse(line) : line
        if (current.count) {
          if (!Array.isArray(result) || result.length !== current.count)
            throw new Error("Incomplete batch response")
          current.resolve(result)
          return
        }
        if (typeof result?.ok !== "boolean") throw new Error("Invalid bloodbox reply")
        if (result.ok && ["stop","boot","park","restore"].includes(current.op)) this.#templates.discardSeed()
        current.resolve(normalize(current.op, result))
      } catch (error) {
        current.reject(error)
        this.abort(error)
      }
    }
    const abort = err => this.abort(err)
    if (this.#templates.mailbox) this.#templates.mailbox.listen(this.#proc, accept, abort)
    else {
      const lines = createInterface({ input: this.#proc.stdout, crlfDelay: Infinity })
      lines.on("error", abort)
      lines.on("line", accept)
    }
  }
  static async open(image, options) {
    const vm = new this(image, options)
    try { await vm.info(); return vm } catch (error) { await vm.abort(error); throw error }
  }
  [checkout](lease) {
    if (this.#lease) throw new Error("Already checked out")
    const system = this.#options[systemGuest]
    if (system && this.#options.port !== "agent")
      throw new Error("System sessions require a connected guest agent")
    this.#check()
    lease.worker = this
    lease.transport = this.transport
    return new this.constructor(system ? this.#options.volume : this.image, {...this.#options, [checkout]:lease})
  }
  #worker() {
    if (!this.#lease.worker) throw new Error("Session checkout has ended")
    return this.#lease.worker
  }
  get pid() { return this.#lease ? this.#lease.worker?.pid : this.#proc.pid }
  get transport() { return this.#lease?.transport ?? (this.#templates.mailbox ? "shared" : "pipe") }
  #fail(error) {
    this.#endSpare()
    this.#templates.close()
    this.#failure ??= error
    for (const job of this.#pending.splice(0)) {
      job.cleanup()
      job.reject(this.#failure)
    }
  }
  #submit({op, bytes, signal, count}) {
    if (this.#failure) return Promise.reject(this.#failure)
    if (signal?.aborted) return Promise.reject(signal.reason)
    if (this.#pending.length >= maxPending) return Promise.reject(new RangeError("Too many pending calls"))
    return new Promise((resolve, reject) => {
      // A stream has no request IDs. Cancelling an in-flight call destroys
      // this VM and rejects its entire queue so replies never get misrouted.
      const cancelled = () => this.abort(signal.reason)
      const cleanup = () => signal?.removeEventListener("abort", cancelled)
      this.#pending.push({ op, resolve, reject, cleanup, count })
      signal?.addEventListener("abort", cancelled, { once: true })
      try {
        if (this.#templates.mailbox) this.#templates.mailbox.send(op, bytes, count)
        else this.#proc.stdin.write(bytes)
      } catch (error) { this.abort(error) }
    })
  }
  get closed() {
    return this.#lease ? !this.#lease.worker || this.#lease.worker.closed :
      this.#closing || Boolean(this.#failure)
  }
  #check(count = 1) {
    if (this.#failure) throw this.#failure
    if (this.#closing) throw new Error("bloodbox closed")
    if (this.#pending.length + this.#waiting + count > maxPending)
      throw new RangeError("Too many pending calls")
  }
  // Multi-step operations own the wire through their cleanup. Other calls
  // may still pipeline when no serial session, batch or job wave is active.
  async [exclusive](fn, {overlap = false} = {}) {
    if (this.#lease) return this.#worker()[exclusive](fn, {overlap})
    this.#check()
    this.#waiting++
    const forks = overlap ? [] : [...this.#forks]
    const start = async () => {
      if (forks.length) await Promise.allSettled(forks)
      // If the previous caller filled the pipe, let those responses drain
      // before a new operation needs several queue entries at once.
      if (this.#pending.length) result("info", await this.#submit(frame("info", {})))
      return fn((op, fields = {}) => this.#submit(frame(op, fields, this.#templates.mailbox)),
                packet => this.#submit(packet))
    }
    const running = (this.#barrier ?? Promise.resolve()).then(start)
    const release = () => {
      this.#waiting--
      if (this.#barrier === barrier) this.#barrier = undefined
    }
    const barrier = running.then(release, release)
    this.#barrier = barrier
    return running
  }
  // Older development controllers ignored the requested capture mode.
  // Ask once, while owning the wire, before submitting any part of a batch.
  async [checkCapture](submit) {
    if (this.#captureChecked) return
    const info = result("info", await submit(frame("info", {})))
    if (!Array.isArray(info.exec_capture)) throw new Error("exec capture requires an updated native controller")
    this.#captureChecked = true
  }
  // Older native binaries refuse the request with code 1, like a failed step.
  async [checkSteps](submit) {
    if (this.#stepsChecked) return
    const info = result("info", await submit(frame("info", {})))
    if (typeof info.run_steps !== "boolean") throw new Error("runSteps requires an updated native controller")
    this.#stepsChecked = true
  }
  async [checkLoopback](submit) {
    if (this.#loopbackChecked) return
    const info = result("info", await submit(frame("info", {})))
    if (typeof info.loopback !== "boolean") throw new Error("Loopback requires an updated native controller")
    this.#loopbackChecked = true
  }
  async [checkJobs](submit) {
    if (this.#jobsChecked) return
    const info = result("info", await submit(frame("info", {})))
    if (info.background_jobs !== true) throw new Error("The native guest does not support background jobs")
    this.#jobsChecked = true
  }
  async [checkCells](submit) {
    if (this.#cellsChecked) return
    const info = result("info", await submit(frame("info", {})))
    if (typeof info.resident_cells !== "boolean") throw new Error("Interpreter cells require an updated native controller")
    this.#cellsChecked = true
  }
  async call(op, fields = {}) {
    if (this.#lease) {
      const options = {...fields}
      const worker = this.#worker()
      if (typeof op !== "string" || reserved.has(op) || (op === "trial" && options.to_mark))
        throw new Error("The session pool owns the worker's lifecycle and mark")
      return worker.call(op, options)
    }
    this.#check()
    if (op === "template" || op === "seal_template")
      throw new TypeError("Use template() or sealTemplate() for descriptor exchange")
    const packet = frame(op, fields, this.#templates.mailbox)
    const check = (op === "trial" && !this.#trialChecked) || (packet.checkCapture && !this.#captureChecked) ||
      (packet.checkSteps && !this.#stepsChecked) || (packet.checkCells && !this.#cellsChecked) ||
      (!this.#ptyChecked && ptyOps.has(op)) || (!this.#loopbackChecked && loopbackOps.has(op)) ||
      (!this.#savepointsChecked && savepointOps.has(op)) || (!this.#jobsChecked && jobOps.has(op))
    if (check) return this[exclusive](async (_, submit) => {
      if (savepointOps.has(op) && !await this[hasSavepoints](submit))
        throw new Error("Savepoints require an updated native controller")
      if (loopbackOps.has(op)) await this[checkLoopback](submit)
      if (jobOps.has(op)) await this[checkJobs](submit)
      if (!this.#ptyChecked && ptyOps.has(op)) {
        const info = result("info", await submit(frame("info", {})))
        if (typeof info.pty !== "boolean") throw new Error("Terminals require an updated native controller")
        this.#ptyChecked = true
      }
      if (op === "trial" && !this.#trialChecked) {
        const info = result("info", await submit(frame("info", {})))
        if (info.trial !== true) throw new Error("Trials require native trial support and checkpoints:true")
        this.#trialChecked = true
        this.#captureChecked = Array.isArray(info.exec_capture)
      }
      if (packet.checkCapture) await this[checkCapture](submit)
      if (packet.checkSteps) await this[checkSteps](submit)
      if (packet.checkCells) await this[checkCells](submit)
      return submit(packet)
    })
    if (this.#forks.size) return this[exclusive]((_, submit) => submit(packet))
    if (!this.#barrier) return this.#submit(packet)
    this.#waiting++
    try { await this.#barrier } finally { this.#waiting-- }
    return this.#submit(packet)
  }
  async checked(op, fields) { return result(op, await this.call(op, fields)) }
  async put(path, data, options) {
    if (this.#lease) return this.#worker().put(path,data,options)
    this.#check()
    const {packet,limit} = transfer("put",path,options)
    const file = this.#templates.prepareInput(data,limit)
    try {
      return await this[exclusive]((_,submit) => {
        packet.signal?.throwIfAborted()
        return this.#templates.upload(file,async () => result("put",await submit(packet)))
      })
    } finally { dropArtifact(file) }
  }
  async openArtifact(path, options) {
    if (this.#lease) return this.#worker().openArtifact(path,options)
    const {packet,limit} = transfer("get",path,options)
    return this[exclusive]((_,submit) => {
      packet.signal?.throwIfAborted()
      return this.#templates.download(limit,async () => result("get",await submit(packet)))
    })
  }
  async get(path, options) {
    const artifact = await this.openArtifact(path,options)
    try { return await artifact.read({signal:options?.signal}) }
    finally { artifact.close() }
  }
  async info() { return JSON.parse((await this.checked("info")).stdout) }
  async metrics() {
    if (mac) throw new Error("KVM metrics require Linux")
    return JSON.parse((await this.checked("metrics")).stdout)
  }
  trim(options = {}) { return this.checked("trim", options) }
  populateMemory(mib, {signal, offset_mib = 0, workers = 4} = {}) {
    if (mac) throw new Error("RAM preparation requires Linux KVM")
    return this.checked("populate_memory", {max_mib:range(mib, 1, 65536, "mib"),
      offset_mib:range(offset_mib, 0, 65536 - mib, "offset_mib"),
      workers:range(workers, 1, 32, "workers"), signal})
  }
  prefetchMemory(maxMiB = 65536, {signal, workers = 2, resident_only = false} = {}) {
    if (typeof resident_only !== "boolean") throw new TypeError("resident_only must be a boolean")
    return this.checked("prefetch_memory", {max_mib:range(maxMiB, 1, 65536, "maxMiB"),
      workers:range(workers, 1, 32, "workers"), resident_only, signal})
  }
  prepareWrites(maxMiB, {signal, workers = 4, resident_only = true} = {}) {
    if (mac) throw new Error("Private RAM preparation requires Linux KVM")
    if (typeof resident_only !== "boolean") throw new TypeError("resident_only must be a boolean")
    return this.checked("prepare_writes", {max_mib:range(maxMiB, 1, 65536, "maxMiB"),
      workers:range(workers, 1, 32, "workers"), resident_only, signal})
  }
  async balloon(targetMiB, {wait_ms = 0, signal} = {}) {
    range(targetMiB, 0, 65536, "targetMiB")
    range(wait_ms, 0, this instanceof System ? 0 : 120000, "wait_ms")
    return this[exclusive](async call => {
      let state = result("balloon", await call("balloon", {target_mib:targetMiB, signal})).balloon
      const end = performance.now() + wait_ms
      while (wait_ms && state.actual_pages !== targetMiB*256) {
        const left = end - performance.now()
        if (left <= 0) throw new Error("Guest balloon has not reached the requested size")
        const ms = Math.max(1, Math.min(25, Math.floor(left)))
        result("advance", await call("advance", {timeout_ms:ms, signal}))
        state = JSON.parse(result("info", await call("info", {signal})).stdout).balloon
      }
      return state
    })
  }
  pause() { return this.checked("pause") }
  resume() { return this.checked("resume") }
  boot() { return this.checked("boot") }
  stop() { return this.checked("stop") }
  park(name, options = {}) { return this.checked("park", {...options, name}) }
  snapshot(name, options = {}) { return this.checked("snapshot", {...options, name}) }
  restore(name) { return this.checked("restore", {name}) }
  delete(name) { return this.checked("delete", {name}) }
  mark() { return this.checked("mark") }
  rewind() { return this.checked("rewind") }
  unmark() { return this.checked("unmark") }
  async createSavepoint() { return validTicket((await this.checked("savepoint")).ticket) }
  async rollback(ticket) { return this.checked("rollback", {ticket:validTicket(ticket)}) }
  async release(ticket) { return this.checked("release", {ticket:validTicket(ticket)}) }
  #capture(call, options, capabilities) {
    return this.#templates.capture(
      async (op, fields) => result(op, await call(op, fields)),
      opener(this.constructor, this.image, this.#options), options, Boolean(this.#options[systemGuest]),
      Boolean(this.#options.volume), capabilities)
  }
  async template(options = {}) {
    if (this.#lease) return this.#worker().template(options)
    return this[exclusive](call => this.#capture(call, options))
  }
  async [finishTrace]() {
    if (this.#lease) throw new Error("Cannot train a session worker")
    return this[exclusive](call => this.#templates.plan(
      async () => result("trace_finish",await call("trace_finish",{}))))
  }
  async sealTemplate() {
    if (this.#lease) throw new Error("Cannot seal a session worker")
    return this[exclusive](call => this.#templates.seal(
      async (op, fields) => result(op, await call(op, fields)),
      opener(this.constructor, this.image, this.#options)))
  }
  #waitingBranch() {
    return new this.constructor(this.image, {checkpoints:true, docker:this.#options.docker, [inherited]:{}})
  }
  // Starting a process takes most of a fork, above all on a Mac that was idle.
  // So one without a guest waits for the next, and ends after a while without a fork.
  #startSpare() {
    if (this.closed || this.#spare) return
    try {
      const vm = this.#waitingBranch()
      this.#spare = {vm, home:process.env.BLOODBOX_HOME, timer:setTimeout(() => this.#endSpare(), spareTime).unref()}
    } catch {} // the next fork starts its own, or tells why not
  }
  #takeSpare() {
    const spare = this.#spare
    this.#spare = undefined
    clearTimeout(spare?.timer)
    if (!spare || spare.vm.closed) return
    if (spare.home === process.env.BLOODBOX_HOME) return spare.vm
    spare.vm.abort()
  }
  async #endSpare() { await this.#takeSpare()?.abort() } // it has no state to lose
  // The branch loads the boot state while this VM is still writing its changes.
  async #forkEarly() {
    const branch = branching(this.image, this.#options)
    let call, seed
    const child = await this[exclusive](async submit => {
      call = submit
      if (!result("info", await call("info")).layers) seed = await this.#capture(call, {})
      else return this.#templates.fork(async (op, fields) => result(op, await call(op, fields)),
        pending => new this.constructor(...branch(pending)))
    }, {overlap:true})
    if (child) {
      try {
        child.#templates.ready()
        await child.info()
        return child
      } catch (error) {
        // Its channels close shortly before it has ended.
        await Promise.race([child.#exited, sleep(2000, undefined, {ref:false})])
        const status = child.#proc.exitCode
        await child.abort(error)
        if (status !== wrongBootState) throw error
        // The boot state of the image was replaced in this moment.
        seed = await this.#capture(call, {})
      }
    }
    try { return await seed.branch() }
    finally { seed.close() }
  }
  async fork(options = {}) {
    if (this.#lease) return this.#worker().fork(options)
    const {boot = "auto", mitigations = "auto", volume} = this.#options
    if (!mac && !Object.keys(options).length && !volume && this.#templates.available &&
        boot === "auto" && mitigations === "auto") {
      // Other forks may overlap with this one. Later calls wait for it,
      // because a second attempt still needs the state from before them.
      const forked = this.#forkEarly(), done = () => this.#forks.delete(forked)
      this.#forks.add(forked)
      forked.then(done, done)
      return forked
    }
    if (!mac || Object.keys(options).length) {
      const seed = await this.template(options)
      try { return await seed.branch() }
      finally { seed.close() }
    }
    // Keep capability discovery and capture inside one barrier. A write
    // queued immediately after fork() must not land in the child.
    return this[exclusive](async call => {
      if (this.#templates.available) {
        const info = result("info", await call("info"))
        if (info.templates === true) {
          // The first branch starts while its template is being written, the next ones have started already.
          const spare = this.#takeSpare()
          let child = spare ?? this.#waitingBranch()
          try {
            const seed = await this.#capture(call, options, info)
            const start = () => {
              // A controller that has ended tells how with its next reply.
              try { child.#templates.give(seed[inherited]) } catch {}
              return child.info()
            }
            try {
              const ready = start()
              this.#startSpare()
              try { await ready } catch (error) {
                if (!spare || this.closed) throw error
                // The waiting process had just ended.
                await child.abort(error)
                child = this.#waitingBranch()
                await start()
              }
            } finally { seed.close() }
            return child
          } catch (error) {
            await child.abort(error)
            throw error
          }
        }
      }
      // Older native Mac controllers support a short-lived named checkpoint.
      const name = "branch-" + randomUUID()
      result("snapshot", await call("snapshot", {name}))
      let child
      try {
        try { child = await this.constructor.open(this.image, {checkpoints:true, docker:this.#options.docker, snapshot:name}) }
        finally { result("delete", await call("delete", {name})) }
        return child
      } catch (err) {
        await child?.close()
        throw err
      }
    })
  }
  async abort(reason = new Error("bloodbox aborted")) {
    if (this.#lease) return this.#lease.worker?.abort(reason)
    this.#closing = true
    const spare = this.#endSpare()
    this.#fail(reason)
    if (this.#proc.exitCode === null && this.#proc.signalCode === null) this.#proc.kill("SIGKILL")
    await Promise.all([this.#exited, spare])
  }
  async close() {
    if (this.#lease) return this.#lease.worker?.close()
    if (!this.#closing) {
      this.#closing = true
      await this.#barrier
      await Promise.allSettled(this.#forks)
      if (this.#templates.mailbox) this.#templates.mailbox.end()
      else this.#proc.stdin.end()
      await this.#endSpare()
    }
    await this.#exited
  }
  async [Symbol.asyncDispose]() { await this.close() }
}

class AgentController extends Controller {
  async batch(requests, {atomic = false} = {}) {
    if (typeof atomic !== "boolean" || !Array.isArray(requests) || requests.length > maxPending)
      throw new TypeError("Supply up to 256 operations and an optional boolean atomic flag")
    const allowed = ["exec","read","write","read_many","edit","info","ping","search","find","python","javascript","shell","cell_close",
                     "original","changes","readlink","original_link","apply","patch","connections","stream",
                     "processes","process_io","exec_many","run_steps"]
    const frames = requests.map(({op, ...fields}) => {
      if (!allowed.includes(op)) throw new TypeError("Invalid batch operation")
      return frame(op, fields)
    })
    if (!frames.length) return []
    return this[exclusive](async (call, submit) => {
      if (mac && frames.some(f => f.checkCapture)) await this[checkCapture](submit)
      if (mac && frames.some(f => f.checkSteps)) await this[checkSteps](submit)
      if (mac && frames.some(f => f.checkCells)) await this[checkCells](submit)
      if (mac && frames.some(f => loopbackOps.has(f.op))) await this[checkLoopback](submit)
      const layered = atomic && (!mac || await this[hasSavepoints](submit))
      let ticket
      if (layered) ticket = validTicket(result("savepoint", await call("savepoint")).ticket)
      else if (atomic) result("mark", await call("mark"))
      try {
        // Bound pipe backpressure and memory even for very large frames.
        const replies = []
        const shared = this.transport === "shared"
        for (let first = 0; first < frames.length;) {
          let past = first
          let total = 0
          do { total += frames[past++].bytes.length }
          while (past < frames.length && past-first < (shared ? 128 : 32) &&
                 total+frames[past].bytes.length <= maxFrame-(shared ? 1 : 0))
          const part = frames.slice(first, past)
          if (shared && part.length > 1 && part.every(f => !f.signal))
            replies.push(...await submit(batch(part,total)))
          else replies.push(...await Promise.all(part.map(submit)))
          first = past
        }
        if (layered) {
          const op = replies.some(r => !r.ok) ? "rollback" : "release"
          result(op, await call(op, {ticket}))
        } else if (atomic) {
          if (replies.some(r => !r.ok)) result("rewind", await call("rewind"))
          result("unmark", await call("unmark"))
        }
        return replies
      } catch (err) {
        // An interrupted protocol or failed rewind leaves the session uncertain.
        if (atomic) await this.abort(err)
        throw err
      }
    })
  }
  advance(milliseconds, {signal} = {}) {
    return this.checked("advance", {timeout_ms: range(milliseconds, 1, 120000, "milliseconds"), signal})
  }
  http(port, path = "/", options = {}) { return guestRequest(this, port, path, options) }
  termOpen(command = ["/bin/sh", "-i"], options = {}) {
    return this.call("term_open", {...options, ...commandFields(command)})
  }
  termIO(stdin = "", options = {}) { return this.call("term_io", {...options, stdin}) }
  termClose() { return this.checked("term_close") }
  job(slot = 1) { return new Job(this, slot) }
  async jobs({signal} = {}) { return (await this.checked("jobs", {signal})).jobs }
  async execMany(commands, {
    atomic = true, dry_run = false, stop_on_error = true, timeout_ms = 10000,
    limit = 16384, capture = "head", base64 = false, signal
  } = {}) {
    if (!Array.isArray(commands) || !commands.length || commands.length > 128 ||
        [atomic,dry_run,stop_on_error,base64].some(value => typeof value !== "boolean") ||
        (dry_run && !atomic)) throw new TypeError("Provide 1-128 commands and boolean options. dry_run requires atomic")
    return this.call("exec_many", {commands:commands.map(stepFields), atomic, dry_run,
      stop_on_error, timeout_ms, limit, capture, base64, signal})
  }
  async runSteps(steps, {
    atomic = true, dry_run = false, stop_on_error = true, timeout_ms = 10000,
    limit = 16384, capture = "head", base64 = false, signal
  } = {}) {
    if (!Array.isArray(steps) || !steps.length || steps.length > 128 ||
        [atomic,dry_run,stop_on_error,base64].some(v => typeof v !== "boolean") ||
        (dry_run && !atomic)) throw new TypeError("Provide 1-128 steps and boolean options. dry_run requires atomic")
    return this.call("run_steps", {steps:steps.map(toolStep), atomic, dry_run, stop_on_error,
                                  timeout_ms, limit, capture, base64, signal})
  }
  async parallel(commands, {
    concurrency = 4, firstSlot = 1, timeout_ms = 10000, limit = 16384, base64 = false, signal
  } = {}) {
    range(concurrency, 1, 8, "concurrency")
    range(firstSlot, 1, 9-concurrency, "firstSlot")
    range(timeout_ms, 1, 120000, "timeout_ms")
    range(limit, 1, 65536, "limit")
    if (!Array.isArray(commands) || commands.length > 256 || typeof base64 !== "boolean")
      throw new TypeError("Provide up to 256 commands and an optional boolean base64 flag")
    const packets = commands.map((command, i) =>
      frame("job_start", {...stepFields(command), signal, slot:firstSlot+i%concurrency}))
    return this[exclusive](async (call, submit) => {
      if (mac && packets.length) await this[checkJobs](submit)
      const results = []
      for (let offset = 0; offset < packets.length; offset += concurrency) {
        const deadline = performance.now() + timeout_ms
        const slots = new Set()
        try {
          for (const packet of packets.slice(offset, offset+concurrency)) {
            result("job_start", await submit(packet))
            slots.add(firstSlot+slots.size)
          }
          for (const slot of slots) {
            const wait_ms = Math.max(0, Math.ceil(deadline-performance.now()))
            let r = await call("job_poll", {slot,wait_ms,limit,base64,signal})
            if (r.running == null) throw new ToolError("job_poll",r)
            const stopped = await call("job_stop", {slot, limit:r.running ? limit : 1, base64})
            if (stopped.running !== false) throw new ToolError("job_stop",stopped)
            slots.delete(slot)
            if (r.running) r = {...stopped, ok:false, timed_out:true, code:124}
            results.push(r)
          }
        } finally {
          // A slot already in use before this operation is never owned.
          const releases = await Promise.allSettled(Array.from(slots, slot => call("job_stop",{slot,limit:1})))
          if (releases.some(s => s.status !== "fulfilled" || s.value.running !== false))
            await this.abort(new Error("Could not release a guest job"))
        }
      }
      return results
    })
  }
  async startJob(command, {slot = 1, ...options} = {}) {
    const job = this.job(slot)
    await this.checked("job_start", {...options, slot, ...(Array.isArray(command) ? {argv: command} : {cmd: command})})
    return job
  }
  async popen(command, {slot = 0, cwd, env, signal} = {}) {
    range(slot,0,8,"slot")
    const id = randomBytes(6).readUIntBE(0,6) || 1
    const r = await this.checked("process_start",{process:id,slot,cwd,env,signal,...commandFields(command)})
    return new Process(this,id,r.slot)
  }
  attachProcess(id) { return new Process(this,id) }
  async processes({signal} = {}) { return (await this.checked("processes",{signal})).processes }
  async connect(port, {timeout_ms = 5000, signal} = {}) {
    range(port,1,65535,"port")
    range(timeout_ms,1,120000,"timeout_ms")
    const id = randomBytes(6).readUIntBE(0,6) || 1
    await this.checked("connect",{connection:id,port,timeout_ms,signal})
    return this.connection(id)
  }
  connection(id) { return new Connection(this,id) }
  async connections({signal} = {}) { return (await this.checked("connections",{signal})).connections }
  waitPort(port, options = {}) { return this.checked("wait_port", {...options, port}) }
  tcp(port, stdin = "", options = {}) { return this.call("tcp", {...options, port, stdin}) }
  python(source, options = {}) { return this.call("python", {...options, source}) }
  javascript(source, options = {}) { return this.call("javascript", {...options, source}) }
  shell(source, options = {}) { return this.call("shell", {...options, source}) }
  trial(command, {language = "exec", ...options} = {}) {
    if (language === "steps") {
      const allowed = ["timeout_ms", "limit", "base64", "capture", "stop_on_error", "signal"]
      if (Object.keys(options).some(k => !allowed.includes(k))) throw new TypeError("Unsupported steps trial options")
      return this.runSteps(command, {...options, atomic:true, dry_run:true})
    }
    const body = language === "exec" ? (Array.isArray(command) ? {argv: command} : {cmd: command})
                                        : {source: command}
    return this.call("trial", {...options, ...body, language, to_mark: false})
  }
  cellClose() { return this.checked("cell_close") }
  exec(command, options = {}) {
    return this.call("exec", { ...options, ...(Array.isArray(command) ? { argv: command } : { cmd: command }) })
  }
  async execBytes(command, options = {}) {
    if (["stdin_base64","base64","data"].some(field => Object.hasOwn(options,field)))
      throw new TypeError("Pass binary stdin directly to execBytes")
    const reply = await this.exec(command, {...options,base64:true,[rawReply]:true})
    return {...reply, stdout:unpack(reply.stdout), stderr:unpack(reply.stderr)}
  }
  write(path, data) {
    if (data instanceof Uint8Array && this.transport === "shared")
      return this.call("write", {path,data,[rawReply]:true}).then(r => {
        r.stdout = r.stdout.toString("base64")
        r.stderr = r.stderr.toString("base64")
        return result("write",r)
      })
    if (data instanceof Uint8Array)
      return this.checked("write", { path, base64: true, data: Buffer.from(data).toString("base64") })
    if (typeof data !== "string") throw new TypeError("Provide text or a Uint8Array")
    return this.checked("write", { path, data })
  }
  async writeMany(files, {atomic = true, signal} = {}) {
    if (!files || typeof files !== "object" || Array.isArray(files))
      throw new TypeError("Expected a mapping of paths to file data")
    const actions = Object.entries(files).map(([path,data]) => ({kind:"write",path,data}))
    const result = await this.apply(actions, {atomic,signal})
    if (!result.ok) throw new ToolError("apply",result)
    return result
  }
  async apply(actions, {atomic = true, check = "", dry_run = false, ...options} = {}) {
    if (mac) throw new Error("Grouped workspace mutations require Linux")
    if (!Array.isArray(actions) || !actions.length || actions.length > 128)
      throw new RangeError("Provide 1-128 actions")
    if (typeof atomic !== "boolean" || typeof dry_run !== "boolean" || typeof check !== "string"
        || (!atomic && (dry_run || check)))
      throw new TypeError("Check and dry_run require atomic mode")
    const allowed = {write:["data","mode"], mkdir:["parents"], move:["to"], remove:[]}
    const packed = actions.map(item => {
      const action = {...item}
      const {kind,path,data} = action
      if (typeof path !== "string" || typeof kind !== "string" || !Object.hasOwn(allowed,kind)
          || Object.keys(action).some(k => k !== "kind" && k !== "path" && !allowed[kind].includes(k)))
        throw new TypeError("Invalid workspace action, path or fields")
      if (kind === "write") {
        if (data instanceof Uint8Array) Object.assign(action,{data:raw(data).toString("base64"),base64:true})
        else if (typeof data !== "string") throw new TypeError("Write requires text or bytes")
        if (action.mode !== undefined) range(action.mode,0,511,"mode")
      }
      if (kind === "move" && typeof action.to !== "string") throw new TypeError("Missing destination")
      if (action.parents !== undefined && typeof action.parents !== "boolean")
        throw new TypeError("Use a boolean for parents")
      return action
    })
    return this.call("apply", {...options, actions:packed, atomic, check, dry_run})
  }
  async read(path, {binary = false, offset = 0, limit = 262144, signal} = {}) {
    const r = await this.checked("read", { path, base64: binary, offset, limit, signal,[rawReply]:binary===true })
    if (r.stdout_truncated) throw new RangeError("Partial read. Use call('read', ...) to page")
    return binary ? unpack(r.stdout) : r.stdout
  }
  async readlink(path, {original = false, binary = false, signal} = {}) {
    const r = await this.checked(original ? "original_link" : "readlink", {path,base64:binary,signal,[rawReply]:binary===true})
    return binary ? unpack(r.stdout) : r.stdout
  }
  async readMany(paths, {binary = false, limit = 16384, signal} = {}) {
    if (!Array.isArray(paths) || new Set(paths).size !== paths.length)
      throw new TypeError("Provide distinct file paths")
    const r = await this.checked("read_many", {paths, base64: binary, limit, signal})
    const data = Object.create(null)
    for (const f of r.files) {
      if (f.truncated) throw new RangeError("Partial read of " + f.path)
      data[f.path] = binary ? Buffer.from(f.stdout ?? "", "base64") : f.stdout ?? ""
    }
    return data
  }
  edit(path, old, data) { return this.checked("edit", {path, old, data}) }
  patch(edits, options = {}) { return this.call("patch", {...options, edits}) }
  async find(glob = "*", options = {}) { return (await this.checked("find", {...options, glob})).scan }
  async search(query, options = {}) { return (await this.checked("search", {...options, query})).scan }
}

export class Box extends AgentController {
  saveVolume(name) { return this.checked("save_volume", {name}) }
  async original(path, {binary = false, offset = 0, limit = 262144, signal} = {}) {
    const r = await this.checked("original", { path, base64: binary, offset, limit, signal,[rawReply]:binary===true })
    if (r.stdout_truncated) throw new RangeError("Partial original file. Use call('original', ...) to page")
    return binary ? unpack(r.stdout) : r.stdout
  }
  async changes(glob = "*", options = {}) { return (await this.checked("changes", {...options,glob})).scan }
}

function raw(value) {
  if (typeof value !== "string" && !(value instanceof Uint8Array))
    throw new TypeError("Use a string or Uint8Array")
  return Buffer.from(value)
}

async function serial(call, bytes, wait_ms, limit, signal, until, more_input = false, port = false) {
  if (typeof more_input !== "boolean") throw new TypeError("Use a boolean more_input flag")
  range(bytes.length,0,port ? 262144 : 4096,"input length")
  range(wait_ms,1,120000,"wait_ms")
  range(limit,1,port ? 262144 : 16384,"limit")
  let until_base64
  if (until != null) {
    range(until.length,1,256,"console marker length")
    until_base64 = until.toString("base64")
  }
  const op = port ? "port_io" : "console"
  const r = result(op, await call(op, {stdin:bytes, base64:true, until_base64,
                                       more_input, wait_ms, limit, signal,[rawReply]:port}))
  const data = unpack(r.stdout)
  if (!Number.isInteger(r.input_bytes) || r.input_bytes < 0 || r.input_bytes > bytes.length ||
      data.length > limit || typeof r.running !== "boolean") throw new Error("Malformed console reply")
  const reply = {data, accepted:r.input_bytes, running:r.running}
  if (!port) return reply
  if (typeof r.connected !== "boolean" || typeof r.console_full !== "boolean")
    throw new Error("Malformed port reply")
  return {...reply, connected:r.connected, console_full:r.console_full}
}

// A full Linux system with a trusted root disk and a COM1 or Virtio console.
// Agent calls require an explicitly configured port and guest service.
export class System extends AgentController {
  #disks
  constructor(disk, {kernel = "ubuntu", memory, cpus = 1, drives = [], snapshot, sparseRam,
                     pagePolicy, prefetch, diskMode, clock, pageReporting, port, [inherited]:seed, [checkout]:lease, transport, spinUs,
                     console:tty = "ttyS0", bootArgs = "quiet loglevel=3 systemd.show_status=false"} = {}) {
    if (process.platform !== "linux") throw new Error("Whole-system guests require Linux KVM")
    if (!["ttyS0", "hvc0"].includes(tty)) throw new TypeError("Use ttyS0 or hvc0 as the console")
    if (port != null && !["agent","raw"].includes(port)) throw new TypeError("Use an agent or raw port")
    if (!Array.isArray(drives) || drives.length > 3) throw new RangeError("Supply up to three extra drives")
    if (typeof bootArgs !== "string" || bootArgs.includes("\0") || Buffer.byteLength(bootArgs) > 768)
      throw new TypeError("Use at most 768 boot argument bytes and no NUL")
    range(cpus, 1, 32, "cpus")
    const ram = range(memory ?? (kernel ? 512 : 128), kernel ? 256 : 64, 65536, "memory")
    super("system", {[systemGuest]:true, volume:identifier(disk), kernel, memory:ram, cpus, console:tty, port,
                     drives:drives.map(identifier), snapshot, sparseRam, pagePolicy, prefetch, diskMode,
                     clock, pageReporting, bootArgs, [inherited]:seed, [checkout]:lease, transport, spinUs})
    this.#disks = drives.length + 1
  }
  saveDisk(name, {index = 0} = {}) {
    return this.checked("save_volume", {name:identifier(name),drive:range(index,0,this.#disks-1,"index")})
  }
  async console(data = "", {wait_ms = 25, limit = 16384, until, more_input, signal} = {}) {
    return serial((op,args) => this.call(op,args), raw(data), wait_ms, limit, signal,
                  until == null ? null : raw(until), more_input)
  }
  async portIO(data = "", {wait_ms = 25, limit = 262144, until, more_input, signal} = {}) {
    return serial((op,args) => this.call(op,args), raw(data), wait_ms, limit, signal,
                  until == null ? null : raw(until), more_input, true)
  }
  agentShell(source, options = {}) { return super.shell(source, options) }
  async waitAgent({timeout_ms = 120000, poll_ms = 50, max_bytes = 1 << 20, signal} = {}) {
    range(timeout_ms,1,3600000,"timeout_ms")
    range(max_bytes,1,64<<20,"max_bytes")
    range(poll_ms,1,120000,"poll_ms")
    return this[exclusive](async call => {
      const end = performance.now() + timeout_ms
      const output = []
      let used = 0
      for (;;) {
        const info = JSON.parse(result("info",await call("info",{signal})).stdout)
        if (info.serial_port !== "agent") throw new Error("Attach an agent port to a provisioned system")
        if (info.port_connected) return Buffer.concat(output,used)
        if (info.state !== "ready") throw new Error("System is " + info.state)
        const left = Math.ceil(end - performance.now())
        if (left <= 0) throw new DOMException("Agent handshake deadline exceeded","TimeoutError")
        if (used === max_bytes) throw new RangeError("Agent boot transcript exceeds max_bytes")
        const part = await serial(call,Buffer.alloc(0),Math.min(poll_ms,left),Math.min(max_bytes-used,16384),signal)
        if (part.data.length) { output.push(part.data); used += part.data.length }
      }
    })
  }
  async powerCycle({force = false} = {}) {
    if (typeof force !== "boolean") throw new TypeError("force must be a boolean")
    return this.checked("power_cycle", {force})
  }
  async waitHalt({data = "", timeout_ms = 60000, max_bytes = 1 << 20, poll_ms = 100, signal} = {}) {
    return this.#collect(null, data, timeout_ms, max_bytes, poll_ms, signal)
  }
  async expect(marker, {data = "", timeout_ms = 10000, max_bytes = 1 << 20, poll_ms = 25, signal} = {}) {
    const needle = raw(marker)
    if (!needle.length) throw new TypeError("A nonempty serial marker is required")
    return this.#collect(needle, data, timeout_ms, max_bytes, poll_ms, signal)
  }
  async portExpect(marker, {data = "", timeout_ms = 10000, max_bytes = 1 << 20, poll_ms = 25, signal} = {}) {
    const needle = raw(marker)
    if (!needle.length) throw new TypeError("A nonempty serial marker is required")
    return this.#collect(needle, data, timeout_ms, max_bytes, poll_ms, signal, true)
  }
  async #collect(needle, data, timeout_ms, max_bytes, poll_ms, signal, port = false) {
    const input = raw(data)
    range(timeout_ms,1,3600000,"timeout_ms")
    range(max_bytes,needle?.length ?? 1,64<<20,"max_bytes")
    range(poll_ms,1,120000,"poll_ms")
    return this[exclusive](async call => {
      const end = performance.now() + timeout_ms
      const send = port ? 262144 : 4096, receive = port ? 262144 : 16384
      let buf = Buffer.alloc(Math.min(receive,max_bytes))
      let taken = 0, used = 0, found = false
      const trigger = needle?.subarray(-256)
      let until = trigger
      for (;;) {
        const left = Math.ceil(end-performance.now())
        if (left <= 0) throw new DOMException("Serial deadline exceeded", "TimeoutError")
        if (used === max_bytes) throw new RangeError("Serial output budget exceeded")
        if (used === buf.length) {
          const larger = Buffer.alloc(Math.min(buf.length * 2,max_bytes))
          buf.copy(larger)
          buf = larger
        }
        const part = await serial(call, input.subarray(taken,taken+send), Math.min(poll_ms,left),
                                  Math.min(receive,buf.length-used), signal, until, input.length-taken > send, port)
        taken += part.accepted
        const previous = used
        part.data.copy(buf,used)
        used += part.data.length
        if (needle === null) {
          if (part.running) continue
          const info = JSON.parse(result("info",await call("info",{})).stdout)
          return {reason:info.halt_reason ?? "unknown",data:Buffer.from(buf.subarray(0,used)),accepted:taken}
        }
        const first = Math.max(0,previous-needle.length+1)
        found ||= buf.subarray(first,used).includes(needle)
        if (found && taken === input.length) return Buffer.from(buf.subarray(0,used))
        if (part.console_full) throw new Error("Drain the console after " + taken + " accepted port bytes")
        if (!part.running) throw new Error("Serial guest halted before marker")
        if (part.data.length) {
          let n = Math.min(used, trigger.length-1)
          while (n && !buf.subarray(used-n, used).equals(trigger.subarray(0,n))) n--
          until = trigger.subarray(n)
        }
      }
    })
  }
  async shell(command, {timeout_ms, max_bytes, signal} = {}) {
    if (typeof command !== "string" || command.includes("\0"))
      throw new TypeError("Supply a shell command without NUL")
    const id = randomUUID()
    const quoted = "'" + command.replaceAll("'", "'\"'\"'") + "'"
    const script = "printf '\\036"+id+"\\037'; /bin/sh -c "+quoted+
                   "; printf '\\036%d\\037"+id+"\\036' \"$?\"\n"
    if (Buffer.byteLength(script) > 4096) throw new RangeError("Command exceeds a terminal line")
    const start = Buffer.from("\x1e"+id+"\x1f")
    const end = Buffer.from("\x1f"+id+"\x1e")
    const output = await this.expect(end, {data:script, timeout_ms, max_bytes, signal})
    const first = output.indexOf(start)
    const last = output.indexOf(end,first+start.length)
    const sep = output.lastIndexOf(0x1e,last)
    const status = output.toString("ascii",sep+1,last)
    if (first < 0 || sep < first+start.length || last <= sep || !/^\d{1,3}$/.test(status) || +status > 255)
      throw new Error("Malformed serial command response")
    return {ok:+status===0, code:+status, stderr:"",
            stdout:output.toString("utf8",first+start.length,sep).replaceAll("\r\n","\n")}
  }
}
