import { existsSync, readFileSync, readdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

const server = process.env.BSWAT_URL ?? "http://127.0.0.1:8443";

/** The highlighter of the changes comes with hundreds of languages and themes, each a file of the build, and with engines this page
 *  does not use (one needs WebAssembly, which its Content-Security-Policy does not allow). All are loaded on demand: what is never
 *  asked for is left out, and `languages.ts` lists the languages. */
const leaveOut: Plugin = {
  name: "leave-out", enforce: "pre",
  resolveId(id) {
    if (id === "shiki/langs") return fileURLToPath(new URL("./src/languages.ts", import.meta.url));
    return /^(@shikijs\/themes\/|shiki\/(wasm|engine\/oniguruma)$|@pierre\/highlights\/themes\/loader$|\.\/backends\/highlights\.js$)/.test(id) ? "\0left-out" : undefined;
  },
  load: (id) => (id === "\0left-out" ? "export default {}" : undefined),
};

/** The licences of the packages that went into the build, as they ask for: `assets/licenses.txt`, linked under Computers. */
const licences: Plugin = {
  name: "licences", apply: "build",
  generateBundle() {
    const roots = new Set([...this.getModuleIds()].flatMap((id) => /^\0?(.*\/node_modules\/(?:@[^/]+\/)?[^/]+)\//.exec(id)?.[1] ?? []));
    roots.add(fileURLToPath(new URL("./node_modules/@fontsource-variable/noto-sans-sc", import.meta.url))); // a style sheet brings it
    const parts = [...roots].filter((root) => existsSync(`${root}/package.json`)).sort().map((root) => {
      const { name, version, license } = JSON.parse(readFileSync(`${root}/package.json`, "utf8"));
      const texts = readdirSync(root).filter((file) => /^(licen[cs]e|notice)/i.test(file)).sort();
      return [`${name} ${version} (${license})`, ...texts.map((file) => readFileSync(`${root}/${file}`, "utf8").trim())].join("\n\n");
    });
    this.emitFile({ type: "asset", fileName: "assets/licenses.txt", source: parts.join(`\n\n${"-".repeat(80)}\n\n`) + "\n" });
  },
};

// Nothing is inlined: the page may load fonts from its own address only (its Content-Security-Policy).
// The output is package data of the Python wheel; `bswat serve` serves it at /app/.
export default defineConfig({
  base: "/app/",
  plugins: [leaveOut, licences, react()],
  build: { outDir: "../src/ma_studio/static/app", emptyOutDir: true, assetsDir: "assets", assetsInlineLimit: 0, chunkSizeWarningLimit: 900 },
  test: { css: true, setupFiles: "src/test-setup.ts" }, // css: the style test reads the sheets
  server: {
    proxy: Object.fromEntries(["/api", "/fonts", "/brand", "/login"].map((path) => [path, server])),
  },
});
