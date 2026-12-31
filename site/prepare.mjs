// Turn docs/ into the pages of the website. The files in docs/ stay the only source.
import { cpSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { dirname, join, posix } from "node:path"
import { fileURLToPath } from "node:url"

const site = dirname(fileURLToPath(import.meta.url))
const root = dirname(site)
const pages = join(site, "pages")
const github = "https://github.com/mako-code/bloodbox/blob/main/"

rmSync(pages, { recursive: true, force: true })
mkdirSync(join(pages, "public"), { recursive: true })
for (const file of readdirSync(join(root, "assets")))
  cpSync(join(root, "assets", file), join(pages, "public", file))

const drop = (text, name) => text.replace(new RegExp(`<!-- ${name} -->.*?<!-- /${name} -->\\n*`, "s"), "")

for (const file of readdirSync(join(root, "docs")).filter(name => name.endsWith(".md"))) {
  let text = readFileSync(join(root, "docs", file), "utf8")
  // The website has its own contents and page navigation.
  text = drop(drop(text, "toc"), "nav")
  // Its theme can differ from the one of the browser, so the class decides and not <picture>.
  text = text.replace(/<p>\s*<picture>.*?srcset="\.\.\/assets\/([\w-]+)-dark\.svg".*?alt="([^"]*)".*?<\/picture>\s*<\/p>/gs,
    (_, name, alt) => `<ThemeImage name="${name}" alt="${alt}" />`)
  // Files outside of docs/ are on GitHub.
  text = text.replace(/\]\((\.\.\/[^)]+)\)/g, (_, path) => `](${github}${posix.normalize("docs/" + path)})`)
  text = text.replace(/\]\(README\.md\)/g, "](documentation.md)")
  writeFileSync(join(pages, file === "README.md" ? "documentation.md" : file), text)
}
cpSync(join(site, "home.md"), join(pages, "index.md"))
