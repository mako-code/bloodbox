// The pipe carries only wakeups. A single shared frame never overlaps
// another request and no native thread waits for the VMM on our behalf.
const fast = new Set(["ping","read","write","info","read_many","readlink","edit"])
const continuation = Buffer.of(1)

// Bytes follow the ordinary validated command header. Replies already
// live in a new Buffer copied from the shared area by the native bridge.
export function binary(op, args) {
  const {stdin, data, base64, ...fields} = args
  const body = (op === "write" ? data : stdin) ?? ""
  if (typeof body !== "string" && !(body instanceof Uint8Array))
    throw new TypeError("Provide text or a Uint8Array")
  const header = JSON.stringify({op,...fields})
  const length = Buffer.byteLength(header)
  const n = Buffer.byteLength(body)
  if (n > 262144 || length+n+5 > (1<<20)) throw new RangeError("Binary request too large")
  const packet = Buffer.allocUnsafe(length+n+5)
  packet[0] = 2
  packet.writeUInt32LE(length,1)
  packet.write(header,5)
  if (typeof body === "string") packet.write(body,5+length)
  else packet.set(body,5+length)
  return packet
}

function streams(packet) {
  if (packet.length < 5) throw new Error("Missing binary header")
  const n = packet.readUInt32LE(0)
  if (!n || n+4 > packet.length) throw new Error("Invalid binary header length")
  const reply = JSON.parse(packet.toString("utf8",4,4+n))
  const {stdout_bytes:out,stderr_bytes:err} = reply
  if (![out,err].every(v => Number.isInteger(v) && v >= 0 && v <= 262144) ||
      4+n+out+err !== packet.length) throw new Error("Invalid binary response lengths")
  reply.stdout = packet.subarray(4+n,4+n+out)
  reply.stderr = packet.subarray(4+n+out)
  return reply
}

export function batch(frames, size) {
  const bytes = Buffer.allocUnsafe(size+1)
  bytes[0] = 0
  let at = 1
  for (const frame of frames) {
    bytes.set(frame.bytes, at)
    at += frame.bytes.length
  }
  if (at !== bytes.length) throw new Error("Invalid shared batch length")
  return {op:"batch",bytes,count:frames.length}
}

// Lossless subset shared with the Python SDK and host/binary.blood.
// Additional options, invalid fields, binary payloads and large messages
// all take the normal JSON route, including the controller's validation.
const shapes = new Map([
  ["exec", [1,"cmd",new Set(["cmd","stdin","capture","limit","timeout_ms","base64"])]],
  ["read", [2,"path",new Set(["path","offset","limit","timeout_ms","base64"])]],
  ["write",[3,"path",new Set(["path","data","timeout_ms","base64"])]],
  ["ping", [4,"",new Set(["timeout_ms"])]],
  ...["shell","python","javascript"].map((op,i) => [op,[5+i,"source",
    new Set(["source","capture","limit","timeout_ms","base64",...(i < 2 ? ["forked"] : [])])]])
])

export function compact(op, args) {
  const shape = shapes.get(op)
  if (!shape) return null
  const [kind,key,allowed] = shape
  for (const field of Object.keys(args)) if (!allowed.has(field)) return null
  const {capture = "head", limit = 16384, timeout_ms = 10000, offset = 0,
         base64 = false, forked = false} = args
  const cap = capture === "head" ? 0 : capture === "tail" ? 1 : capture === "head_tail" ? 2 : -1
  const text = key ? args[key] : ""
  const body = kind === 3 ? args.data : kind === 1 && args.stdin !== undefined ? args.stdin : ""
  if (typeof text !== "string" || typeof body !== "string" || text.length + body.length > 16360 ||
      base64 !== false || typeof forked !== "boolean" || cap < 0 ||
      !Number.isInteger(timeout_ms) || timeout_ms < 1 || timeout_ms > 120000 ||
      !Number.isInteger(limit) || limit < 1 || limit > 262144 ||
      !Number.isSafeInteger(offset) || offset < 0 || !text.isWellFormed?.() || !body.isWellFormed?.())
    return null
  const n = Buffer.byteLength(text)
  const size = 24+n+Buffer.byteLength(body)
  if (size > 16384) return null
  const packet = Buffer.allocUnsafe(size)
  packet[0] = 3
  packet[1] = kind + (forked ? 3 : 0)
  packet.writeUInt16LE(cap, 2)
  packet.writeUInt32LE(timeout_ms, 4)
  packet.writeUInt32LE(limit, 8)
  packet.writeUInt32LE(offset >>> 0, 12)
  packet.writeUInt32LE(Math.floor(offset / 4294967296), 16)
  packet.writeUInt32LE(n, 20)
  if (n) packet.write(text, 24)
  if (body.length) packet.write(body, 24+n)
  return packet
}

function decode(packet, request) {
  if (request[0] === 2) return streams(packet)
  if (packet[0] !== 3) return JSON.parse(packet)
  if (request[0] !== 3 || packet.length < 20) throw new Error("Unexpected compact response")
  const flags = packet.readUInt32LE(0)
  const code = packet.readUInt32LE(4)
  const out = packet.readUInt32LE(8), err = packet.readUInt32LE(12)
  const limit = request.readUInt32LE(8)
  if ((flags !== 3 && flags !== 259) || code > 255 || out > limit || err > limit ||
      packet.length !== 20+out+err) throw new Error("Invalid compact result")
  const r = {ok:code===0, code, stdout:packet.toString("utf8",20,20+out),
    stderr:packet.toString("utf8",20+out), timed_out:false, stdout_bytes:out, stderr_bytes:err,
    stdout_truncated:false, stderr_truncated:false, reflink:false, elapsed_us:packet.readUInt32LE(16)}
  if (request[1] >= 5) r.running = flags === 259
  return r
}

export class Mailbox {
  #bridge
  #channel
  #queue = []
  #spin
  #sync = 0
  #scheduled
  #ended = false
  #accept
  #abort

  constructor(bridge, spin) {
    this.#bridge = bridge
    this.#channel = bridge.channel()
    this.#spin = spin
  }
  get fd() { return this.#channel.fd }
  get input() { return this.#channel.input }
  listen(proc, accept, abort) {
    this.#accept = accept
    this.#abort = abort
    proc.stdout.on("error", abort)
    proc.stdout.on("data", bytes => {
      if (!this.#channel) return
      try {
        if (bytes.length !== 1 || bytes[0] !== 98 || !this.#queue.length)
          throw new Error("Unexpected shared channel notification")
        this.#sync = 0
        this.#finish(this.#bridge.receive(this.#channel, 0))
        this.#pump()
      } catch (error) { abort(error) }
    })
  }
  send(op, bytes, count) {
    this.#queue.push({op, bytes, count})
    if (this.#queue.length === 1 && !this.#scheduled) this.#pump()
  }
  #finish(reply) {
    if (!reply) throw new Error("Missing shared response")
    const request = this.#queue[0]
    let result
    if (request.count) {
      // When the next JSON reply would fill the 8 MiB mapping the VMM
      // sends a complete prefix, then waits for a one-byte release frame.
      const part = JSON.parse(reply)
      const answers = request.answers ??= []
      if (!Array.isArray(part) || !part.length || part.length > request.count-answers.length ||
          part.some(r => typeof r?.ok !== "boolean")) throw new Error("Invalid shared batch reply")
      answers.push(...part)
      if (answers.length < request.count) {
        request.bytes = continuation
        return
      }
      result = answers
    } else result = decode(reply, request.bytes)
    this.#queue.shift()
    this.#accept(result)
  }
  #pump() {
    while (this.#channel && this.#queue.length) {
      // Repeated immediately-completed calls can otherwise monopolize
      // microtasks and prevent a timer or cancellation from running.
      if (this.#sync >= 16) {
        this.#scheduled = setImmediate(() => {
          this.#scheduled = undefined
          this.#sync = 0
          try { this.#pump() } catch (error) { this.#abort(error) }
        })
        return
      }
      const {op, bytes} = this.#queue[0]
      const packet = bytes[0] <= 4 ? bytes : bytes.subarray(0, -1)
      this.#bridge.post(this.#channel, packet)
      const spin = packet.length <= 8192 && fast.has(op) ? this.#spin : 0
      const reply = this.#bridge.receive(this.#channel, spin)
      if (!reply) return
      this.#sync++
      this.#finish(reply)
    }
    if (this.#ended && this.#channel) this.#bridge.end(this.#channel)
  }
  end() {
    this.#ended = true
    if (!this.#queue.length && this.#channel) this.#bridge.end(this.#channel)
  }
  close() {
    if (this.#scheduled) clearImmediate(this.#scheduled)
    if (this.#channel) this.#bridge.disconnect(this.#channel)
    this.#channel = null
    this.#queue.length = 0
  }
}
