// Check the links and anchors between the built pages.
import { existsSync, readdirSync, readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const dist = join(dirname(fileURLToPath(import.meta.url)), ".vitepress/dist")
const base = "/bloodbox/"
const html = new Map(readdirSync(dist).filter(name => name.endsWith(".html"))
  .map(name => [name, readFileSync(join(dist, name), "utf8")]))
const ids = new Map([...html].map(([name, text]) => [name, new Set([...text.matchAll(/ id="([^"]+)"/g)].map(m => m[1]))]))
const broken = new Set()
let links = 0
for (const [name, text] of html) {
  for (const [, target] of text.matchAll(/ (?:href|src)="([^"]+)"/g)) {
    if (!target.startsWith(base) && !target.startsWith("#")) continue
    links++
    const [path, fragment] = target.split("#")
    const file = path ? decodeURI(path.slice(base.length)) || "index" : name.slice(0, -5)
    const page = html.has(file) ? file : file + ".html"
    if (!html.has(page) ? !existsSync(join(dist, file)) : fragment && !ids.get(page).has(decodeURIComponent(fragment)))
      broken.add(`${name}: ${target}`)
  }
}
console.log(`${html.size} pages, ${links} links, ${broken.size} broken`)
if (broken.size) {
  console.error([...broken].join("\n"))
  process.exit(1)
}
