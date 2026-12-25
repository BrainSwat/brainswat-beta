import { expect, test } from "vitest";
import { blocks, follow, inline, pictured } from "./markdown";

const kinds = (s: string) => inline(s).map((p) => p.is);

test("emphasis, code, links and pictures in a line", () => {
  expect(kinds("a **b** *c* ~~d~~ `e*f*` [g](https://x.y) ![h](i.png)").filter((k) => k !== "text")).toEqual(["bold", "italic", "struck", "code", "link", "image"]);
  expect(inline("这是*斜体*字")[1]).toEqual({ is: "italic", parts: [{ is: "text", text: "斜体" }] });
  expect(inline("**用 `run` 启动**")[0]).toEqual({ is: "bold", parts: [{ is: "text", text: "用 " }, { is: "code", text: "run" }, { is: "text", text: " 启动" }] });
  expect(inline('![图](<a b.png>) ![c](d.png "title")').filter((p) => p.is === "image")).toEqual([{ is: "image", alt: "图", src: "a b.png" }, { is: "image", alt: "c", src: "d.png" }]);
  expect(inline("[![badge](https://a/b.svg)](https://c)")).toEqual([{ is: "link", href: "https://c", parts: [{ is: "image", alt: "badge", src: "https://a/b.svg" }] }]);
});

test("names, globs and sums stay as they are written", () => {
  for (const s of ["src/*.ts and *.js", "src/**/*.ts, app/**", "2*3*4", "snake_case_name", "__init__.py and __main__.py", "a * b * c", "MA_TEST_*, MA_DISABLE_*", "`a", "[x] done", "*.ts,*.js", "tests/*/a/*"])
    expect(inline(s), s).toEqual([{ is: "text", text: s }]);
});

test("lists: nested, numbered on, with boxes and code inside", () => {
  expect(blocks("- a\n  - b\n1. c\n2. d")).toMatchObject([{ ordered: false, items: [{ blocks: [{ text: "a" }, { is: "list", items: [{}] }] }] }, { ordered: true, items: [{}, {}] }]);
  expect(blocks("1. a\n\n2. b\n\ntext\n\n3. c")).toMatchObject([{ start: 1, items: [{}, {}] }, { text: "text" }, { start: 3 }]);
  expect(blocks("- [x] a\n- [ ] b")).toMatchObject([{ items: [{ done: true }, { done: false }] }]);
  expect(blocks("1. run\n\n   ```sh\n   ls\n     x\n   ```\n2. b")).toMatchObject([{ items: [{ blocks: [{ text: "run" }, { is: "code", lang: "sh", text: "ls\n  x" }] }, {}] }]);
  expect(blocks("- a\n\nafter")).toMatchObject([{ is: "list" }, { is: "text", text: "after" }]);
});

test("blocks", () => {
  expect(blocks("| a | b |\n| :-: | --: |\n| 1 | 2 \\| 3 |")).toEqual([{ is: "table", head: ["a", "b"], align: ["center", "right"], rows: [["1", "2 | 3"]] }]);
  expect(blocks("## A ##\n---\n> b\n> c").map((b) => b.is)).toEqual(["heading", "rule", "quote"]);
  expect(blocks("```js\n# not a heading\n")).toEqual([{ is: "code", lang: "js", text: "# not a heading\n" }]);
  expect(blocks("one | two\nthree")).toMatchObject([{ is: "text" }, { is: "text" }]);
});

test("a file's wrapped lines are one paragraph, a reply's are not", () => {
  expect(blocks("one\ntwo")).toHaveLength(2);
  expect(blocks("one\ntwo\n\n中文\n接着", true)).toEqual([{ is: "text", text: "one two" }, { is: "text", text: "中文接着" }]);
  expect(blocks("Title\n=====\nx  \ny", true)).toEqual([{ is: "heading", level: 1, text: "Title" }, { is: "text", text: "x\ny" }]);
  expect(blocks("---\nname: a\n---\n<!-- no -->\nb", true)).toEqual([{ is: "code", lang: "yaml", text: "name: a" }, { is: "text", text: "b" }]);
});

test("the HTML a README uses for layout", () => {
  expect(blocks('<p align="center">\n    <img src="docs/a b.png" alt="Logo" width="80">\n</p>\n<h1 align="center">Name</h1>\nText with <b>bold</b>.', true)).toEqual([
    { is: "text", text: "![Logo](<docs/a b.png>)" }, { is: "heading", level: 1, text: "Name" }, { is: "text", text: "Text with bold." }]);
  expect(inline((blocks('<a href="https://x.y"><img alt="CI" src="https://x.y/b.svg"></a>', true)[0] as { text: string }).text)).toEqual([{ is: "link", href: "https://x.y", parts: [{ is: "image", alt: "CI", src: "https://x.y/b.svg" }] }]);
  expect(blocks("<details><summary>More</summary>\n\n- a\n</details>", true).map((b) => b.is)).toEqual(["text", "list"]);
  expect(blocks("```html\n<p>x</p>\n<!-- c -->\n```\n`<b>`, <number> and <script>1</script>", true)).toEqual([{ is: "code", lang: "html", text: "<p>x</p>\n<!-- c -->" }, { is: "text", text: "`<b>`, <number> and <script>1</script>" }]);
  expect(blocks("<b>as an agent wrote it</b>")).toEqual([{ is: "text", text: "<b>as an agent wrote it</b>" }]);
});

test("every input ends, also a strange one", () => {
  for (const s of ["-", "- ", "1.", ">", "|", "|-|", "```", "    ", "* * *", "  - a\n- b\n - c", "- a\n\n\n", "#", "---", "\t- a\n\t\t- b", "![", "[a](b", "**", "- - a", "> - a\n>   - b"])
    for (const file of [true, false]) expect(Array.isArray(blocks(s, file)), s).toBe(true);
  const t = performance.now();
  inline("[".repeat(4000)); inline("*a ".repeat(4000)); inline("![a](".repeat(2000)); inline("`".repeat(4000)); blocks("- a\n".repeat(4000), true); inline("**a ".repeat(3000)); inline("_a ".repeat(4000)); blocks("<a href='x'>".repeat(1500), true); blocks("<h1>".repeat(1500), true); blocks("<!--".repeat(3000), true); blocks("```\n".repeat(1501), true);
  expect(performance.now() - t).toBeLessThan(3000);
});

test("where a link leads", () => {
  expect(follow("docs/zh/a.md", "../img/b%20c.png#x")).toEqual({ path: "docs/img/b c.png" });
  expect(follow("docs/a.md", "/README.md")).toEqual({ path: "README.md" });
  expect(follow("a.md", "https://x.y/z")).toEqual({ web: "https://x.y/z" });
  for (const bad of ["../x", "#part", "javascript:alert(1)", "//evil.example/x", "mailto:a@b", "data:text/html,x", "."]) expect(follow("a.md", bad), bad).toBeNull();
});

test("a text's own pictures are known by their files", () => {
  expect(pictured("看：\n\n![封面](intro/cover.png) ![b](<a b.png> \"t\") ![w](https://x.test/a.png) [no](c.png)")).toEqual(["intro/cover.png", "a b.png"]);
});
