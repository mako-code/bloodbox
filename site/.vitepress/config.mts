import { readFileSync } from "node:fs"
import { defineConfig } from "vitepress"

const url = "https://mako-code.github.io/bloodbox/"
const description = "Experimental microVM sandbox written in Blood"
const repository = "https://github.com/mako-code/bloodbox"

// The index in docs/README.md decides the order of the sidebar.
const index = readFileSync(new URL("../../docs/README.md", import.meta.url), "utf8")
  .split("<!-- index -->")[1].split("<!-- /index -->")[0]
const sidebar = index.split("\n### ").slice(1).map(section => ({
  text: section.split("\n")[0],
  items: [...section.matchAll(/\*\*\[([^\]]+)\]\(([\w-]+)\.md\)/g)].map(([, text, page]) => ({ text, link: `/${page}` }))
}))

export default defineConfig({
  title: "Bloodbox",
  description,
  lang: "en",
  base: "/bloodbox/",
  srcDir: "pages",
  cleanUrls: true,
  sitemap: { hostname: url },
  head: [
    ["link", { rel: "icon", type: "image/svg+xml", href: "/bloodbox/icon.svg" }],
    ["meta", { property: "og:type", content: "website" }],
    ["meta", { property: "og:image", content: url + "social.png" }],
    ["meta", { name: "twitter:card", content: "summary_large_image" }]
  ],
  transformHead: ({ pageData }) => [
    ["meta", { property: "og:title", content: pageData.title || "Bloodbox" }],
    ["meta", { property: "og:description", content: description }]
  ],
  markdown: {
    theme: { light: "github-light", dark: "github-dark" },
    // The same anchors as on GitHub, so that links work in both places.
    anchor: { slugify: text => text.toLowerCase().replace(/[^\p{L}\p{N}_\- ]/gu, "").replace(/ /g, "-") }
  },
  themeConfig: {
    logo: { light: "/logo-light.svg", dark: "/logo-dark.svg", alt: "Bloodbox" },
    siteTitle: false,
    nav: [
      { text: "Quickstart", link: "/quickstart" },
      { text: "Documentation", link: "/documentation", activeMatch: "^/(?!quickstart|cookbook|cli|api).+" },
      { text: "Cookbook", link: "/cookbook" },
      { text: "Reference", activeMatch: "^/(cli|api)", items: [
        { text: "Command line", link: "/cli" }, { text: "Python API", link: "/api" }
      ] }
    ],
    sidebar,
    outline: { level: [2, 3] },
    search: {
      provider: "local",
      options: {
        // The guide explains a feature, so it comes before the reference.
        miniSearch: { searchOptions: { boostDocument: (id) => /\/(api|cli)(#|$)/.test(id) ? 0.3 : 1 } }
      }
    },
    socialLinks: [{ icon: "github", link: repository }],
    editLink: {
      // Runs in the browser, so it cannot use the names above.
      pattern: ({ filePath }) => "https://github.com/mako-code/bloodbox/edit/main/docs/" +
        (filePath === "documentation.md" ? "README.md" : filePath),
      text: "Edit this page"
    },
    footer: {
      message: `Source-available under the <a href="${repository}/blob/main/LICENSE">PolyForm Noncommercial License</a>`
    }
  }
})
