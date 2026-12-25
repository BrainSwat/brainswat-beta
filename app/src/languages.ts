// The languages a change is coloured in. The highlighter brings about 300, most of which no project here has; each is a file of its
// own in the build, and one that is missing here is shown without colours. `vite.config.ts` puts this in the place of `shiki/langs`.
const load = {
  astro: () => import("@shikijs/langs/astro"), bat: () => import("@shikijs/langs/bat"), c: () => import("@shikijs/langs/c"), clojure: () => import("@shikijs/langs/clojure"),
  cmake: () => import("@shikijs/langs/cmake"), cpp: () => import("@shikijs/langs/cpp"), csharp: () => import("@shikijs/langs/csharp"), css: () => import("@shikijs/langs/css"),
  dart: () => import("@shikijs/langs/dart"), diff: () => import("@shikijs/langs/diff"), docker: () => import("@shikijs/langs/docker"), dotenv: () => import("@shikijs/langs/dotenv"),
  elixir: () => import("@shikijs/langs/elixir"), erlang: () => import("@shikijs/langs/erlang"), fsharp: () => import("@shikijs/langs/fsharp"), go: () => import("@shikijs/langs/go"),
  graphql: () => import("@shikijs/langs/graphql"), groovy: () => import("@shikijs/langs/groovy"), haskell: () => import("@shikijs/langs/haskell"), hcl: () => import("@shikijs/langs/hcl"),
  html: () => import("@shikijs/langs/html"), ini: () => import("@shikijs/langs/ini"), java: () => import("@shikijs/langs/java"), javascript: () => import("@shikijs/langs/javascript"),
  json: () => import("@shikijs/langs/json"), jsonc: () => import("@shikijs/langs/jsonc"), jsonl: () => import("@shikijs/langs/jsonl"), jsx: () => import("@shikijs/langs/jsx"),
  julia: () => import("@shikijs/langs/julia"), kotlin: () => import("@shikijs/langs/kotlin"), less: () => import("@shikijs/langs/less"), lua: () => import("@shikijs/langs/lua"),
  makefile: () => import("@shikijs/langs/makefile"), markdown: () => import("@shikijs/langs/markdown"), mdx: () => import("@shikijs/langs/mdx"), nginx: () => import("@shikijs/langs/nginx"),
  nix: () => import("@shikijs/langs/nix"), ocaml: () => import("@shikijs/langs/ocaml"), perl: () => import("@shikijs/langs/perl"), php: () => import("@shikijs/langs/php"),
  postcss: () => import("@shikijs/langs/postcss"), powershell: () => import("@shikijs/langs/powershell"), prisma: () => import("@shikijs/langs/prisma"), properties: () => import("@shikijs/langs/properties"),
  protobuf: () => import("@shikijs/langs/protobuf"), python: () => import("@shikijs/langs/python"), r: () => import("@shikijs/langs/r"), ruby: () => import("@shikijs/langs/ruby"),
  rust: () => import("@shikijs/langs/rust"), sass: () => import("@shikijs/langs/sass"), scala: () => import("@shikijs/langs/scala"), scss: () => import("@shikijs/langs/scss"),
  solidity: () => import("@shikijs/langs/solidity"), sql: () => import("@shikijs/langs/sql"), svelte: () => import("@shikijs/langs/svelte"), swift: () => import("@shikijs/langs/swift"),
  toml: () => import("@shikijs/langs/toml"), tsx: () => import("@shikijs/langs/tsx"), typescript: () => import("@shikijs/langs/typescript"), vue: () => import("@shikijs/langs/vue"),
  xml: () => import("@shikijs/langs/xml"), yaml: () => import("@shikijs/langs/yaml"), zig: () => import("@shikijs/langs/zig"), shellscript: () => import("@shikijs/langs/shellscript"),
};
export const bundledLanguages = { ...load, dockerfile: load.docker, cmd: load.bat, yml: load.yaml, zsh: load.shellscript, bash: load.shellscript, sh: load.shellscript, tf: load.hcl, tfvars: load.hcl, "objective-c": load.c };
