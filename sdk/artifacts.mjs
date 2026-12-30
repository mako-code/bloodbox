// Sealed host memory files are independent of guest and session lifetime.
// Borrowing retains the descriptor through a queued call or outstanding
// positional read. Explicit close prevents any further borrows immediately.
import {closeSync, read} from "node:fs"

const handles = new WeakMap()
const key = Symbol()
export function dropArtifact(file) {
  if (!--file.refs) closeSync(file.fd)
}
const cleanup = new FinalizationRegistry(dropArtifact)
export function borrowArtifact(artifact) {
  const file = handles.get(artifact)
  if (!file) throw new Error("Artifact closed")
  file.refs++
  return file
}
export function receivedArtifact(fd,size) {
  return new Artifact(key,fd,size)
}

async function bytes(file, offset, length, signal) {
  signal?.throwIfAborted()
  if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(length) ||
      length < 0 || length > file.size - offset)
    throw new RangeError("Read outside artifact")
  const out = Buffer.allocUnsafe(length)
  let at = 0
  while (at < length) {
    // Keep an outstanding read bounded and allow the event loop to run.
    const n = await new Promise((resolve,reject) =>
      read(file.fd,out,at,Math.min(length-at,1<<20),offset+at,
           (err,n) => err ? reject(err) : resolve(n)))
    signal?.throwIfAborted()
    if (!n) throw new Error("Short artifact read")
    at += n
  }
  return out
}

export class Artifact {
  #size
  constructor(token, fd, size) {
    if (token !== key) throw new TypeError("Use vm.openArtifact()")
    const file = {fd,size,refs:1}
    handles.set(this,file)
    cleanup.register(this,file,this)
    this.#size = size
  }
  get size() { return this.#size }
  get closed() { return !handles.has(this) }
  async read({offset = 0, length = this.#size-offset, signal} = {}) {
    const file = borrowArtifact(this)
    try { return await bytes(file,offset,length,signal) }
    finally { dropArtifact(file) }
  }
  async *chunks({chunkSize = 1<<20, signal} = {}) {
    if (!Number.isInteger(chunkSize) || chunkSize < 1 || chunkSize > 16<<20)
      throw new RangeError("Use 1 byte to 16 MiB per chunk")
    if (this.closed) throw new Error("Artifact closed")
    signal?.throwIfAborted()
    // No extra descriptor reference survives a yield. A consumer can
    // abandon an iterator or close its artifact between chunks.
    for (let at=0; at<this.#size; at+=chunkSize)
      yield await this.read({offset:at,length:Math.min(chunkSize,this.#size-at),signal})
  }
  [Symbol.asyncIterator]() { return this.chunks() }
  close() {
    const file = handles.get(this)
    if (!file) return
    handles.delete(this)
    cleanup.unregister(this)
    dropArtifact(file)
  }
  [Symbol.dispose]() { this.close() }
  async [Symbol.asyncDispose]() { this.close() }
}
