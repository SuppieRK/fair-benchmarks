import { defineConfig } from "astro/config";

export default defineConfig({
  site: "https://suppierk.github.io",
  base: "/fair-benchmarks",
  trailingSlash: "always",
  output: "static",
});
