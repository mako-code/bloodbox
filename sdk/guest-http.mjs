// Decode one bounded guest HTTP/1.x response. All transport stays inside
// the VM, including DNS-free loopback. No redirects, host fetch or cookies.
const bodyLimit = 256 << 10
const reserved = new Set(["host", "content-length", "connection", "transfer-encoding", "expect"])
const integer = (n, max) => Number.isInteger(n) && n > 0 && n <= max

function dechunk(raw) {
  const pieces = []
  let at = 0
  while (at < raw.length) {
    const end = raw.indexOf("\r\n", at)
    if (end < 0 || end-at > 1024) throw new Error("Missing HTTP chunk size")
    const size = raw.toString("latin1", at, end).split(";",1)[0]
    if (!/^[a-fA-F0-9]{1,14}$/.test(size)) throw new Error("Invalid HTTP chunk size")
    const n = parseInt(size, 16)
    at = end + 2
    if (!n) {
      // Trailer fields terminate at a blank line. Do not mix them into
      // headers which were received and validated before the body.
      if (raw.indexOf("\r\n\r\n", end) !== raw.length-4)
        throw new Error("Incomplete HTTP chunk stream")
      return Buffer.concat(pieces)
    }
    if (at+n+2 > raw.length || raw[at+n] !== 13 || raw[at+n+1] !== 10)
      throw new Error("Incomplete HTTP chunk")
    pieces.push(raw.subarray(at, at+n))
    at += n+2
  }
  throw new Error("Missing final HTTP chunk")
}

function response(raw, method) {
  let at = 0
  while (at < raw.length) {
    const split = raw.indexOf("\r\n\r\n", at)
    if (split < 0 || split-at > 65536) throw new Error("Invalid HTTP response headers")
    const lines = raw.toString("latin1", at, split).split("\r\n")
    const match = /^HTTP\/1\.[01] ([1-5][0-9]{2})(?: ([^\r\n]*))?$/.exec(lines.shift())
    if (!match) throw new Error("Invalid HTTP status")
    const status = Number(match[1])
    const headers = new Headers()
    for (const line of lines) {
      const delim = line.indexOf(":")
      if (delim <= 0) throw new Error("Invalid HTTP header")
      headers.append(line.slice(0,delim), line.slice(delim+1).trim())
    }
    at = split + 4
    if (status < 200) {
      if (status === 101) throw new Error("HTTP upgrade unsupported")
      continue
    }
    const empty = method === "HEAD" || [204,205,304].includes(status)
    const length = headers.get("content-length")
    const coding = headers.get("transfer-encoding")
    let body = raw.subarray(at)
    if (coding != null && length != null) throw new Error("Ambiguous HTTP response framing")
    if (!empty && coding != null) {
      if (coding.toLowerCase() !== "chunked") throw new Error("Unsupported HTTP transfer encoding")
      body = dechunk(body)
    } else if (!empty && length != null && (!/^\d+$/.test(length) || Number(length) !== body.length)) {
      throw new Error("HTTP body length mismatch")
    }
    return new Response(empty ? null : body, {status, statusText:match[2] ?? "", headers})
  }
  throw new Error("Missing HTTP response")
}

export async function guestRequest(vm, port, path, {
  method = "GET", headers = {}, body = "", timeout_ms = 5000, max_bytes = bodyLimit, signal
} = {}) {
  if (!integer(port,65535) || !integer(timeout_ms,120000) || !integer(max_bytes,bodyLimit))
    throw new RangeError("Invalid port, timeout or HTTP response budget")
  if (typeof path !== "string" || !/^\/[!-~]*$/.test(path) ||
      typeof method !== "string" || !/^[A-Z]{1,16}$/.test(method))
    throw new TypeError("Use an uppercase HTTP method and an encoded absolute path")
  if (typeof body !== "string" && !(body instanceof Uint8Array))
    throw new TypeError("Provide a string or Uint8Array body")
  const data = Buffer.from(body)
  const lines = [method+" "+path+" HTTP/1.1", "Host: 127.0.0.1:"+port, "Connection: close",
                 "Content-Length: "+data.length]
  for (const [k,v] of Object.entries(headers)) {
    if (reserved.has(k.toLowerCase()) || !/^[a-zA-Z0-9_-]+$/.test(k) ||
        typeof v !== "string" || !/^[ -~]*$/.test(v))
      throw new TypeError("Invalid or reserved HTTP header")
    lines.push(k+": "+v)
  }
  const head = Buffer.from(lines.join("\r\n")+"\r\n\r\n", "ascii")
  if (head.length + data.length > bodyLimit) throw new RangeError("HTTP request exceeds 256 KiB")
  const r = await vm.tcp(port, Buffer.concat([head,data]), {limit:max_bytes,base64:true,timeout_ms,signal})
  if (r.timed_out) throw new DOMException("Guest HTTP timed out", "TimeoutError")
  if (!r.ok) throw new Error(r.error || Buffer.from(r.stderr,"base64").toString())
  if (r.stdout_truncated) throw new RangeError("HTTP response exceeded the wire budget")
  return response(Buffer.from(r.stdout, "base64"), method)
}
