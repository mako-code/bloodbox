// Common helpers for checked Node and Bun benchmarks on Linux.
import {strict as assert} from "node:assert"
import {readFileSync} from "node:fs"
import {createHash} from "node:crypto"
import {resolve} from "node:path"
import {fileURLToPath} from "node:url"

export const root = fileURLToPath(new URL("../",import.meta.url))
export const runtime = process.versions.bun ? "bun" : "node"
export function hashes(files) {
  return Object.fromEntries(files.map(x=>[x,
    createHash("sha256").update(readFileSync(resolve(root,x))).digest("hex")]))
}

export function number(values, name, lo, hi) {
  const n = Number(values[name])
  assert.ok(Number.isInteger(n) && n >= lo && n <= hi,"out of range --"+name)
  return n
}
export function select(values, name, choices) {
  const result = values[name].split(",")
  assert.ok(result.length === new Set(result).size && result.every(x=>choices.includes(x)),
    "invalid --"+name)
  return result
}
export function stats(latencies) {
  const sorted = latencies.slice().sort((a,b)=>a-b)
  const pct = n => sorted[Math.ceil(sorted.length*n)-1]
  return {p50:pct(.50),p95:pct(.95),p99:pct(.99),max:sorted.at(-1),
          mean:latencies.reduce((s,n)=>s+n,0)/sorted.length}
}
export function order(items,i) {
  const cut = i%items.length
  const result = items.slice(cut).concat(items.slice(0,cut))
  return Math.floor(i/items.length)%2 ? result.reverse() : result
}
export function memory(pid) {
  const raw = readFileSync("/proc/"+pid+"/smaps_rollup","utf8")
  return Number(/^Pss:\s+([0-9]+)/m.exec(raw)[1])
}
export function clock() { return Number(process.hrtime.bigint())/1000 }
