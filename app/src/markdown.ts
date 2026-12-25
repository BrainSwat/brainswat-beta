// Reads Markdown into plain data; ui.tsx makes elements of it. Nothing here produces HTML.

export type Inline =
  | { is: "text" | "code"; text: string }
  | { is: "bold" | "italic" | "struck"; parts: Inline[] }
  | { is: "link"; href: string; parts: Inline[] }
  | { is: "image"; src: string; alt: string }
  | { is: "break" };
export type Block =
  | { is: "code"; lang: string; text: string }
  | { is: "heading"; level: number; text: string }
  | { is: "text"; text: string }
  | { is: "quote"; blocks: Block[] }
  | { is: "rule" }
  | { is: "table"; head: string[]; align: ("left" | "center" | "right")[]; rows: string[][] }
  | { is: "list"; ordered: boolean; start: number; items: { done?: boolean; blocks: Block[] }[] };

const TARGET = String.raw`\((?:<([^<>\n]+)>|([^()\s]+(?:\([^()\s]*\)[^()\s]*)*))(?:\s+(?:"[^"]*"|'[^']*'))?\)`;
const IMAGE = String.raw`!\[([^\]]*)\]${TARGET}`;
// One alternative per kind, in this order. A lone * or _ inside a name, a glob or a sum is not emphasis.
const PARTS = new RegExp([
  "(?<code>(`+)(?!`)[^\\n]*?[^`]\\2(?!`))",
  `(?<image>${IMAGE})`,
  String.raw`(?<link>\[((?:!\[[^\]]*\]\([^)]*\)|[^\[\]])+)\]${TARGET})`,
  String.raw`(?<auto><https?://[^\s<>]+>)`,
  String.raw`(?<bold>(?<!\/)\*\*(?=[^\s/*.])(?:[^*]|\*(?!\*))+?\*\*|(?<![\w])__(?=[^\s_])[^_]+__(?!\w|\.\w))`,
  String.raw`(?<struck>~~(?=\S)[^~]+~~)`,
  String.raw`(?<italic>(?<![\w*/.])\*(?=[\p{L}\p{N}"“「（(${"`"}])[^*\n]*?[^\s*]\*(?![\w*/]|\.\w)|(?<![\w/.-])_(?=[\p{L}\p{N}"“「（(${"`"}])[^_\n]*?[^\s_]_(?![\w/-]|\.\w))`,
].join("|"), "gu");

export function inline(text: string): Inline[] {
  const out: Inline[] = [];
  let at = 0;
  for (const m of text.matchAll(PARTS)) {
    const g = m.groups!;
    const all = m[0];
    if (m.index > at) out.push({ is: "text", text: text.slice(at, m.index) });
    at = m.index + all.length;
    if (g.code) out.push({ is: "code", text: all.replace(/^`+|`+$/g, "").replace(/^ (.*\S.*) $/, "$1") });
    else if (g.image) { const [, alt, a, b] = new RegExp(`^${IMAGE}$`).exec(all)!; out.push({ is: "image", alt: alt!, src: (a ?? b)! }); }
    else if (g.link) {
      const [, label, a, b] = new RegExp(String.raw`^\[((?:!\[[^\]]*\]\([^)]*\)|[^\[\]])+)\]${TARGET}$`).exec(all)!;
      out.push({ is: "link", href: (a ?? b)!, parts: inline(label!) });
    } else if (g.auto) out.push({ is: "link", href: all.slice(1, -1), parts: [{ is: "text", text: all.slice(1, -1) }] });
    else if (g.italic) out.push({ is: "italic", parts: inline(all.slice(1, -1)) });
    else out.push({ is: g.bold ? "bold" : "struck", parts: inline(all.slice(2, -2)) });
  }
  if (at < text.length) out.push({ is: "text", text: text.slice(at) });
  // A line that ends in a backslash or two spaces, and <br>.
  return out.flatMap((p) => (p.is === "text" && /\n|<br\s*\/?>/i.test(p.text)
    ? p.text.split(/\n|<br\s*\/?>/i).flatMap((t, i): Inline[] => [...(i ? [{ is: "break" } as const] : []), ...(t ? [{ is: "text", text: t } as const] : [])]) : [p]));
}

const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])(\s+|$)/;
const FENCE = /^\s*(`{3,}|~{3,})\s*([^`]*)$/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
const TABLE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
const indent = (l: string) => /^\s*/.exec(l)![0].replace(/\t/g, "    ").length;
const cells = (row: string) => row.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
const isTable = (a: string, b: string | undefined) => a.includes("|") && !!b && b.includes("-") && TABLE.test(b) && cells(a).length === cells(b).length;

/** `file`: a Markdown file, whose lines are wrapped by its writer. In a reply every line stands by itself. */
export function blocks(source: string, file = false): Block[] {
  let lines = source.replace(/\r\n?/g, "\n").split("\n");
  const out: Block[] = [];
  if (file && lines[0] === "---") { // what tools read at the top of a file
    const end = lines.indexOf("---", 1);
    if (end > 1 && /^[\w-]+:/.test(lines[1]!)) { out.push({ is: "code", lang: "yaml", text: lines.slice(1, end).join("\n") }); lines = lines.slice(end + 1); }
  }
  return [...out, ...read(file ? plain(lines.join("\n")).split("\n") : lines, file)];
}

const LAYOUT = new RegExp([
  "(?<kept>^[ \\t]*(`{3,}|~{3,})[^\\n]*\\n[\\s\\S]*?^[ \\t]*\\2[ \\t]*$|`[^`\\n]+`)", "<!--[\\s\\S]*?-->",
  "(?:^[ \\t]+)?(?:<img\\b(?<img>[^>]*)>|<a\\b(?<a>[^>]*)>(?<label>(?:(?!<a\\b)[\\s\\S]){0,2000}?)</a>|<h(?<level>[1-6])\\b[^>]*>(?<title>[\\s\\S]{0,2000}?)</h\\k<level>>",
  "(?<block></?(?:p|div|center|details|summary)(?:\\s[^>]*)?/?>)|</?(?:picture|source|b|strong|i|em|u|kbd|sub|sup|span|small|font)(?:\\s[^>]*)?/?>)",
].join("|"), "gim");
const attribute = (tag: string, name: string) => { const m = new RegExp(`\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s"'>]+))`, "i").exec(tag); return (m?.[1] ?? m?.[2] ?? m?.[3] ?? "").replace(/&amp;/g, "&"); };

/** The HTML that READMEs use for layout, as Markdown. Other tags stay as they are written, as text. */
function plain(text: string): string {
  return text.replace(LAYOUT, (all: string, ...rest: unknown[]) => {
    const g = rest[rest.length - 1] as Record<string, string | undefined>;
    if (g.kept) return all;
    if (g.img !== undefined) { const src = attribute(g.img, "src"); return src ? `![${attribute(g.img, "alt").replace(/[[\]\n]/g, " ")}](<${src}>)` : ""; }
    if (g.a !== undefined) { const to = attribute(g.a, "href"); const label = plain(g.label!).replace(/\s+/g, " ").trim(); return to && label ? `[${label}](<${to}>)` : label; }
    if (g.level) return `\n\n${"#".repeat(Number(g.level))} ${plain(g.title!).replace(/\s+/g, " ").trim()}\n\n`;
    return g.block ? "\n\n" : "";
  });
}

function read(lines: string[], file: boolean): Block[] {
  const out: Block[] = [];
  for (let i = 0; i < lines.length;) {
    const line = lines[i]!;
    const start = i;
    const fence = FENCE.exec(line);
    const heading = HEADING.exec(line);
    const item = ITEM.exec(line);
    if (!line.trim()) i += 1;
    else if (fence) {
      const close = new RegExp(`^\\s*${fence[1]![0]}{${fence[1]!.length},}\\s*$`);
      for (i += 1; i < lines.length && !close.test(lines[i]!);) i += 1;
      const pad = indent(line);
      out.push({ is: "code", lang: fence[2]!.trim(), text: lines.slice(start + 1, i).map((l) => l.slice(Math.min(pad, indent(l)))).join("\n") });
      i += 1;
    } else if (isTable(line, lines[i + 1])) {
      for (i += 2; i < lines.length && lines[i]!.includes("|");) i += 1;
      out.push({ is: "table", head: cells(line), rows: lines.slice(start + 2, i).map(cells),
        align: cells(lines[start + 1]!).map((c) => (/^:.*:$/.test(c) ? "center" : c.endsWith(":") ? "right" : "left")) });
    } else if (heading) { out.push({ is: "heading", level: heading[1]!.length, text: heading[2]! }); i += 1; }
    else if (RULE.test(line)) { out.push({ is: "rule" }); i += 1; }
    else if (item) i = list(lines, i, file, out);
    else if (/^\s{0,3}>/.test(line)) {
      while (i < lines.length && /^\s{0,3}>/.test(lines[i]!)) i += 1;
      out.push({ is: "quote", blocks: read(lines.slice(start, i).map((l) => l.replace(/^\s{0,3}> ?/, "")), file) });
    } else if (file && indent(line) >= 4) {
      while (i < lines.length && (indent(lines[i]!) >= 4 || !lines[i]!.trim())) i += 1;
      out.push({ is: "code", lang: "", text: lines.slice(start, i).map((l) => l.replace(/^(\t| {4})/, "")).join("\n").trimEnd() });
    } else if (!file) { out.push({ is: "text", text: line.trim() }); i += 1; }
    else {
      let under = 0;
      for (i += 1; i < lines.length; i += 1) {
        const l = lines[i]!;
        if (/^\s{0,3}(=+|-{2,})\s*$/.test(l)) { under = l.includes("=") ? 1 : 2; break; }
        if (!l.trim() || FENCE.test(l) || HEADING.test(l) || RULE.test(l) || /^\s{0,3}>/.test(l) || /^\s*([-*+]|1[.)])\s/.test(l) || isTable(l, lines[i + 1])) break;
      }
      const text = lines.slice(start, i).reduce((all, l) => join(all, l), "").trim();
      out.push(under ? { is: "heading", level: under, text } : { is: "text", text });
      if (under) i += 1;
    }
  }
  return out;
}

/** Wrapped lines are one paragraph; between Chinese characters the line end is not a space. */
function join(before: string, line: string): string {
  if (!before) return line.trimStart();
  if (/( {2}|\\)$/.test(before)) return `${before.replace(/( +|\\)$/, "")}\n${line.trimStart()}`;
  const wide = /[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]$/.test(before) && /^\s*[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]/.test(line);
  return `${before}${wide ? "" : " "}${line.trimStart()}`;
}

function list(lines: string[], from: number, file: boolean, out: Block[]): number {
  const first = ITEM.exec(lines[from]!)!;
  const base = indent(first[1]!);
  const ordered = /\d/.test(first[2]!);
  const items: { done?: boolean; blocks: Block[] }[] = [];
  let i = from;
  while (i < lines.length) {
    const m = ITEM.exec(lines[i]!);
    if (!m || indent(m[1]!) > base + 1 || indent(m[1]!) < base || /\d/.test(m[2]!) !== ordered || RULE.test(lines[i]!)) break;
    const box = /^\[([ xX])\]\s+/.exec(lines[i]!.slice(m[0].length));
    const own = [lines[i]!.slice(m[0].length + (box?.[0].length ?? 0))];
    const inner = Math.min(m[0].length, base + 4);
    for (i += 1; i < lines.length; i += 1) {
      const l = lines[i]!;
      if (!l.trim()) {
        let next = i; while (next < lines.length && !lines[next]!.trim()) next += 1;
        if (next < lines.length && indent(lines[next]!) >= base + 2) { own.push(""); continue; }
        if (next < lines.length && ITEM.test(lines[next]!) && indent(lines[next]!) >= base) i = next;
        break;
      }
      if (indent(l) >= base + 2) own.push(l.slice(Math.min(inner, indent(l))));
      else if (file && !ITEM.test(l) && !HEADING.test(l) && !FENCE.test(l) && !/^\s*>/.test(l) && own[own.length - 1]) own.push(l);
      else break;
    }
    items.push({ ...(box ? { done: box[1] !== " " } : {}), blocks: read(own, file) });
  }
  out.push({ is: "list", ordered, start: ordered ? parseInt(first[2]!, 10) : 1, items });
  return i;
}

/** Where a link of a file leads: a web address, another file of the project, or nothing that can be opened. */
export function follow(from: string, href: string): { web: string } | { path: string } | null {
  if (/^https?:\/\//i.test(href)) return { web: href };
  if (/^[a-z][a-z\d+.-]*:|^\/\/|^#/i.test(href)) return null;
  let path = href.replace(/[?#].*$/, "");
  try { path = decodeURIComponent(path); } catch { /* as it is written */ }
  const at = path.startsWith("/") ? [] : from.split("/").slice(0, -1);
  for (const part of path.split("/")) {
    if (part === "..") { if (!at.length) return null; at.pop(); } else if (part && part !== ".") at.push(part);
  }
  return at.length ? { path: at.join("/") } : null;
}

/** The files a text shows as pictures, so that they are not shown a second time beside it. */
export const pictured = (text: string): string[] => [...text.matchAll(/!\[[^\]\n]*\]\((?:<([^>\n]+)>|([^()\s]+))/g)]
  .flatMap(([, a, b]) => { const to = follow("", (a ?? b)!); return to && "path" in to ? [to.path] : []; });
