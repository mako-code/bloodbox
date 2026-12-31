import "@fontsource-variable/geist"
import "@fontsource-variable/geist-mono"
import Theme from "vitepress/theme-without-fonts"
import ThemeImage from "./ThemeImage.vue"
import "./style.css"

export default {
  extends: Theme,
  enhanceApp: ({ app }) => { app.component("ThemeImage", ThemeImage) }
}
