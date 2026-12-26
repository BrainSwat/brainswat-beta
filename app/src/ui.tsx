import { createPortal } from "react-dom";
import { topDialog } from "./controls";
import { Icon } from "./icons";
import { State } from "./State";
import { Fragment, createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { T } from "./i18n";
import { blocks, follow, inline, type Block, type Inline } from "./markdown";

export { Dialog } from "./controls";
export { Icon } from "./icons";

/** `failed`: stays until it is closed or the next action begins. `"keep"`: no failure, but it stays until it is closed. A function: takes back what was done. */
type Say = (text: string, failed?: boolean | "keep" | (() => void)) => void;
const Toast = createContext<Say>(() => undefined);
export const useSay = () => useContext(Toast);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [shown, setShown] = useState<{ text: string; within?: Element; keep?: boolean; undo?: () => void }>({ text: "" });
  const { text, within } = shown;
  const stays = shown.within !== undefined;
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const box = useRef<HTMLDivElement>(null);
  const kept = useRef(false);
  const close = () => { kept.current = false; setShown({ text: "" }); };
  // Dialogs lie above the page; what is shown last lies above them.
  useEffect(() => { if (text) { try { box.current?.hidePopover(); box.current?.showPopover(); } catch { /* an old browser shows it in the page */ } } }, [shown]);
  const say: Say = (next, how) => {
    const undo = typeof how === "function" ? how : undefined, bad = undo ? false : how;
    if (!next && kept.current) return;
    kept.current = bad === "keep";
    // A failure stays until it is read: inside the open dialog, as nothing outside of one can be clicked.
    setShown({ text: next, within: bad ? topDialog() ?? document.body : undefined, keep: bad === "keep", undo });
    clearTimeout(timer.current);
    if (!bad) timer.current = setTimeout(() => setShown({ text: "" }), undo ? 8000 : 3500);
  };
  const toast = <div id="toast" ref={box} popover="manual" role={stays && !shown.keep ? "alert" : "status"} className={`${text ? "on" : ""} ${stays ? "bad" : shown.undo ? "undo" : ""}`}>{text && <State is={stays && !shown.keep ? "bad" : "ok"} />}<span>{text}</span>
    {shown.undo && <button type="button" className="ghost s" onClick={() => { clearTimeout(timer.current); close(); shown.undo!(); }}><Icon name="back" size={14} />{T("撤销", "Undo")}</button>}
    {stays && <button type="button" className="ghost only" onClick={(e) => { e.stopPropagation(); close(); }} aria-label={T("关闭", "Close")}><Icon name="close" /></button>}</div>;
  return <Toast.Provider value={say}>{children}{within ? createPortal(toast, within) : toast}</Toast.Provider>;
}

/** A page opened over plain http from another computer has no `navigator.clipboard`; there the older way still works. */
async function toClipboard(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* the older way */ }
  const back = document.activeElement as HTMLElement | null;
  const area = Object.assign(document.createElement("textarea"), { value: text });
  (topDialog() ?? document.body).append(area); // a dialog keeps the focus inside itself
  area.select();
  try { return document.execCommand("copy"); } catch { return false; } finally { area.remove(); back?.focus(); }
}
/** Copies and says so, or says that it could not; `done` in place of "Copied". Returns whether it did. */
export function useCopy() {
  const say = useSay();
  return async (text: string, done = T("已复制", "Copied")): Promise<boolean> => {
    const ok = await toClipboard(text);
    say(ok ? done : T("复制不了，请选中文字自己复制", "Cannot copy; select the text and copy it yourself"), !ok);
    return ok;
  };
}

/** A command to run by hand, with a button that copies it. */
export function Command({ text }: { text: string }) {
  const copy = useCopy();
  return <div className="cmdline"><code>{text}</code><button type="button" className="ghost" aria-label={T("复制命令", "Copy the command")} title={T("复制", "Copy")} onClick={() => void copy(text)}><Icon name="copy" /></button></div>;
}

/** Runs one request at a time and says why it failed; `busy` disables what started it. */
export function useAct() {
  const say = useSay();
  const [busy, setBusy] = useState(false);
  const act = async <R,>(work: () => Promise<R>): Promise<R | undefined> => {
    if (busy) return undefined;
    setBusy(true);
    say("");
    try {
      return await work();
    } catch (err) {
      say((err as Error).message, true);
      return undefined;
    } finally {
      setBusy(false);
    }
  };
  return { busy, act };
}

function CodeBlock({ text, lang }: { text: string; lang: string }) {
  const [copied, setCopied] = useState(false);
  const copy = useCopy();
  return <div className="codeblock"><div><span>{lang}</span><button type="button" onClick={() => void copy(text).then((ok) => { if (ok) { setCopied(true); setTimeout(() => setCopied(false), 1500); } })}>
    <Icon name={copied ? "check" : "copy"} />{copied ? T("已复制", "Copied") : T("复制", "Copy")}</button></div><pre>{text}</pre></div>;
}

/** Where the pictures in a Markdown text come from and what a link to a file opens; `path` is the text's own file, or "". */
export interface FileLinks { path: string; picture: (path: string) => string; open: (path: string) => void }

function Picture({ src, alt, open }: { src: string; alt: string; open?: () => void }) {
  const [broken, setBroken] = useState(false);
  if (broken) return <em>[{T("图片打不开", "Picture not found")}{alt && T(`：${alt}`, `: ${alt}`)}]</em>;
  const picture = <img src={src} alt={alt} loading="lazy" onError={() => setBroken(true)} />;
  return open ? <button type="button" className="shot" title={T("放大看", "Look closer")} onClick={open}>{picture}</button> : picture;
}

/** Markdown as elements: nothing an agent writes becomes HTML, a link opens only web pages or files of the project, and a
    picture on the web is a link, so that reading it never calls another site. `doc`: a file, whose writer wrapped its lines. */
export function Prose({ text, file, doc = false }: { text: string; file?: FileLinks; doc?: boolean }) {
  const line = (source: string): ReactNode[] => parts(inline(source), false);
  const parts = (list: Inline[], linked: boolean): ReactNode[] => list.map((p, i) => {
    switch (p.is) {
      case "text": return p.text;
      case "break": return <br key={i} />;
      case "code": return <code key={i}>{p.text}</code>;
      case "bold": return <b key={i}>{parts(p.parts, linked)}</b>;
      case "italic": return <i key={i}>{parts(p.parts, linked)}</i>;
      case "struck": return <s key={i}>{parts(p.parts, linked)}</s>;
      case "image": case "link": {
        const image = p.is === "image";
        const to = follow(file?.path ?? "", image ? p.src : p.href);
        const label = image ? p.alt || T("图片", "picture") : parts(p.parts, true);
        if (image && file && to && "path" in to) return <Picture key={to.path} src={file.picture(to.path)} alt={p.alt} open={linked ? undefined : () => file.open(to.path)} />;
        if (linked || !to) return <Fragment key={i}>{label}</Fragment>;
        if ("web" in to) return <a key={i} href={to.web} target="_blank" rel="noopener noreferrer">{label}</a>;
        return file ? <button key={i} type="button" className="link" onClick={() => file.open(to.path)}>{label}</button> : <Fragment key={i}>{label}</Fragment>;
      }
    }
  });
  const show = (list: Block[], tight = false): ReactNode[] => list.map((b, i) => {
    switch (b.is) {
      case "code": return <CodeBlock key={i} lang={b.lang} text={b.text} />;
      case "heading": return <h5 key={i} className={`h${b.level}`} aria-level={doc ? Math.min(6, b.level + 2) : undefined}>{line(b.text)}</h5>;
      case "text": return tight && !i ? <Fragment key={i}>{line(b.text)}</Fragment> : <p key={i}>{line(b.text)}</p>;
      case "quote": return <blockquote key={i}>{show(b.blocks)}</blockquote>;
      case "rule": return <hr key={i} />;
      case "table": return <div className="tbl" key={i}><table><thead><tr>{b.head.map((c, n) => <th key={n} style={{ textAlign: b.align[n] }}>{line(c)}</th>)}</tr></thead>
        <tbody>{b.rows.map((row, r) => <tr key={r}>{row.map((c, n) => <td key={n} style={{ textAlign: b.align[n] }}>{line(c)}</td>)}</tr>)}</tbody></table></div>;
      case "list": {
        const items = b.items.map((item, n) => <li key={n} className={item.done === undefined ? undefined : "task"}>
          {item.done !== undefined && <input type="checkbox" checked={item.done} disabled readOnly aria-label={item.done ? T("已完成", "Done") : T("未完成", "Not done")} />}{show(item.blocks, true)}</li>);
        return b.ordered ? <ol key={i} start={b.start}>{items}</ol> : <ul key={i}>{items}</ul>;
      }
    }
  });
  return <div className={doc ? "prose doc" : "prose"}>{show(blocks(text, doc))}</div>;
}
