/* Topology Studio · Safe, zero-dependency Markdown renderer for Brain replies, milestone reports, and task reports.
 * Classic script sharing the global scope; loaded after core.js in index.html.
 *
 * Security model: all input is HTML-escaped FIRST before any Markdown syntax is transformed into a fixed allowlist of
 * tags. Raw HTML in untrusted model output always renders as visible text. Only http:// and https:// URLs become <a>
 * links (with target="_blank" rel="noopener noreferrer"). Images never emit <img>, except in the file viewer (F64),
 * which passes `image` to turn a path inside the project into its own address. */

let _mdImage = null; // set only while renderMarkdown runs with an `image` option

function _mdEscapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function _mdIsSafeUrl(escapedUrl) {
  return /^https?:\/\/[^\s<>]+$/i.test(escapedUrl);
}

/** Parse inline Markdown on an ALREADY HTML-escaped string. */
function _mdRenderInline(escapedText) {
  if (!escapedText) return "";
  const tokens = [];
  const stash = (html) => {
    const idx = tokens.length;
    tokens.push(html);
    return `\x00T${idx}\x00`;
  };

  let s = escapedText;

  // 1. Inline code spans (double or single backticks); content is not parsed further.
  s = s.replace(/``([^`]+?)``|`([^`\n]+?)`/g, (_m, dbl, sgl) => {
    const code = dbl !== undefined ? dbl.trim() : sgl;
    return stash(`<code>${code}</code>`);
  });

  // 2. Images: ![alt](url) -> never emit <img>; render safe http(s) as a link, otherwise plain text.
  s = s.replace(/!\[([^\]]*)\]\(((?:[^()\s]+|\([^()\s]*\))+)\)/g, (full, alt, url) => {
    const src = _mdImage?.(url.replaceAll("&amp;", "&"));
    if (src) return stash(`<img src="${_mdEscapeHtml(src)}" alt="${alt}" loading="lazy">`);
    if (_mdIsSafeUrl(url)) {
      const label = alt ? _mdFormatEmphasis(alt) : url;
      return stash(`<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    }
    return stash(full);
  });

  // 3. Links: [label](url) -> only http:// and https:// become <a>; others stay visible text.
  s = s.replace(/\[([^\]]+)\]\(((?:[^()\s]+|\([^()\s]*\))+)\)/g, (full, label, url) => {
    if (_mdIsSafeUrl(url)) {
      return stash(`<a href="${url}" target="_blank" rel="noopener noreferrer">${_mdFormatEmphasis(label)}</a>`);
    }
    return stash(full);
  });

  // 4. Emphasis on remaining text.
  s = _mdFormatEmphasis(s);

  // 5. Restore stashed inline code / links (up to 2 passes for code inside link labels).
  for (let pass = 0; pass < 2 && s.includes("\x00T"); pass += 1) {
    s = s.replace(/\x00T(\d+)\x00/g, (_m, idx) => tokens[Number(idx)] ?? "");
  }
  return s;
}

function _mdFormatEmphasis(s) {
  // Bold + italic (***text***)
  s = s.replace(/\*\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*\*/g, "<strong><em>$1</em></strong>");
  // Bold (**text**)
  s = s.replace(/\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*/g, "<strong>$1</strong>");
  // Bold (__text__) only at non-word boundaries so snake_case identifiers stay intact.
  s = s.replace(/(^|[^\w])__([^\s_](?:[^_]*?[^\s_])?)__(?=$|[^\w])/g, "$1<strong>$2</strong>");
  // Italic (*text*)
  s = s.replace(/\*([^\s*](?:[^*]*?[^\s*])?)\*/g, "<em>$1</em>");
  // Italic (_text_) only at non-word boundaries.
  s = s.replace(/(^|[^\w])_([^\s_](?:[^_]*?[^\s_])?)_(?=$|[^\w])/g, "$1<em>$2</em>");
  return s;
}

function _mdFenceOpen(line) {
  const m = line.match(/^[ ]{0,3}(`{3,}|~{3,})/);
  return m ? { ch: m[1][0], len: m[1].length } : null;
}

function _mdFenceClose(line, fence) {
  const m = line.match(/^[ ]{0,3}(`{3,}|~{3,})[ \t]*$/);
  return Boolean(m && m[1][0] === fence.ch && m[1].length >= fence.len);
}

function _mdIsHr(line) {
  return /^[ ]{0,3}(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$/.test(line);
}

function _mdHeadingMatch(line) {
  return line.match(/^[ ]{0,3}(#{1,4})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$/);
}

function _mdIsTableSeparator(line) {
  if (!line || !line.includes("|")) return false;
  // GitHub accepts one dash per column (`|-|:-:|`), and models write it. A lone `-` with no pipe is a list or a rule.
  return /^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/.test(line);
}

function _mdSplitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells = [];
  let cur = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      cur += "|";
      i += 1;
    } else if (trimmed[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += trimmed[i];
    }
  }
  cells.push(cur.trim());
  return cells;
}

function _mdListItemMatch(line) {
  const m = line.match(/^([ \t]*)(?:([-*+])|(\d+)\.)[ \t]+(.*)$/);
  if (!m) return null;
  const indent = m[1].replace(/\t/g, "  ").length;
  return {
    indent,
    ordered: m[3] !== undefined,
    text: m[4],
  };
}

function _mdIsBlockStart(lines, i) {
  const line = lines[i];
  if (!line || !line.trim()) return true;
  if (_mdFenceOpen(line)) return true;
  if (_mdHeadingMatch(line)) return true;
  if (_mdIsHr(line)) return true;
  if (/^[ ]{0,3}&gt;(?:[ \t]|$)/.test(line)) return true;
  if (_mdListItemMatch(line)) return true;
  if (line.includes("|") && i + 1 < lines.length && _mdIsTableSeparator(lines[i + 1])) return true;
  return false;
}

/** Parse block-level Markdown on an array of ALREADY HTML-escaped lines. */
function _mdRenderBlocks(lines, depth = 0) {
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Blank line
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Fenced code block (language tag ignored; content not parsed; unclosed fence closes at EOF)
    const fence = _mdFenceOpen(line);
    if (fence) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !_mdFenceClose(lines[i], fence)) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1; // consume closing fence
      out.push(`<pre><code>${codeLines.join("\n")}</code></pre>`);
      continue;
    }

    // Heading (# to ####)
    const heading = _mdHeadingMatch(line);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level}>${_mdRenderInline(heading[2])}</h${level}>`);
      i += 1;
      continue;
    }

    // Horizontal rule
    if (_mdIsHr(line)) {
      out.push("<hr>");
      i += 1;
      continue;
    }

    // Blockquote (escaped `>` is `&gt;`)
    if (/^[ ]{0,3}&gt;(?:[ \t]|$)/.test(line)) {
      const quoteLines = [];
      while (i < lines.length && /^[ ]{0,3}&gt;(?:[ \t]|$)/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^[ ]{0,3}&gt;[ \t]?/, ""));
        i += 1;
      }
      const inner = depth < 4
        ? _mdRenderBlocks(quoteLines, depth + 1)
        : `<p>${quoteLines.map(_mdRenderInline).join("<br>")}</p>`;
      out.push(`<blockquote>${inner}</blockquote>`);
      continue;
    }

    // GFM pipe table
    if (line.includes("|") && i + 1 < lines.length && _mdIsTableSeparator(lines[i + 1])) {
      const header = _mdSplitTableRow(line);
      i += 2; // skip header and separator
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|") && !_mdFenceOpen(lines[i])) {
        rows.push(_mdSplitTableRow(lines[i]));
        i += 1;
      }
      const colCount = Math.max(header.length, ...rows.map((r) => r.length));
      const padCells = (cells) => {
        const padded = cells.slice();
        while (padded.length < colCount) padded.push("");
        return padded;
      };
      const thHtml = padCells(header).map((cell) => `<th>${_mdRenderInline(cell)}</th>`).join("");
      const bodyHtml = rows.length
        ? `<tbody>${rows.map((r) => `<tr>${padCells(r).map((cell) => `<td>${_mdRenderInline(cell)}</td>`).join("")}</tr>`).join("")}</tbody>`
        : "";
      out.push(`<div class="md-table-wrap"><table><thead><tr>${thHtml}</tr></thead>${bodyHtml}</table></div>`);
      continue;
    }

    // Unordered / ordered list with up to 1 level of nesting
    const firstItem = _mdListItemMatch(line);
    if (firstItem) {
      const topOrdered = firstItem.ordered;
      const topIndent = firstItem.indent;
      const items = [];
      while (i < lines.length) {
        const cur = _mdListItemMatch(lines[i]);
        if (!cur) break;
        if (cur.indent >= topIndent + 2 && items.length > 0) {
          const parent = items[items.length - 1];
          if (!parent.sub) parent.sub = { ordered: cur.ordered, items: [] };
          parent.sub.items.push(cur.text);
          i += 1;
        } else if (cur.indent <= topIndent + 1 && cur.ordered === topOrdered) {
          items.push({ text: cur.text, sub: null });
          i += 1;
        } else {
          break;
        }
      }
      const tag = topOrdered ? "ol" : "ul";
      const liHtml = items.map((item) => {
        let subHtml = "";
        if (item.sub) {
          const subTag = item.sub.ordered ? "ol" : "ul";
          subHtml = `<${subTag}>${item.sub.items.map((t) => `<li>${_mdRenderInline(t)}</li>`).join("")}</${subTag}>`;
        }
        return `<li>${_mdRenderInline(item.text)}${subHtml}</li>`;
      }).join("");
      out.push(`<${tag}>${liHtml}</${tag}>`);
      continue;
    }

    // Paragraph (consecutive non-blank lines until next block start)
    const paraLines = [];
    while (i < lines.length && lines[i].trim() && (paraLines.length === 0 || !_mdIsBlockStart(lines, i))) {
      paraLines.push(lines[i]);
      i += 1;
    }
    if (paraLines.length) {
      out.push(`<p>${paraLines.map(_mdRenderInline).join("<br>")}</p>`);
    }
  }

  return out.join("");
}

/**
 * Render untrusted Markdown text to safe HTML.
 * Pure function: input string -> HTML string.
 */
function renderMarkdown(src, { image = null } = {}) {
  if (src == null) return "";
  const normalized = String(src).replace(/\r\n?/g, "\n").replaceAll("\x00", "");
  if (!normalized.trim()) return "";
  const escaped = _mdEscapeHtml(normalized);
  _mdImage = image;
  try {
    return _mdRenderBlocks(escaped.split("\n"), 0);
  } finally {
    _mdImage = null;
  }
}
