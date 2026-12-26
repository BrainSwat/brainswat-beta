// One file, as a tab of the middle: to look at, never to change. What it shows and how is decided by ma_core/file_preview.py.
import { Suspense, lazy, useEffect, useState, type ReactNode } from "react";
import { Office } from "./Connect";
import { Path } from "./FileName";
import { address, size, type Info, type Source } from "./Files";
import { Safe } from "./Safe";
import { api, q, type ApiError } from "./api";
import { Menu, Segments, Select, Tip } from "./controls";
import { PHONE } from "./frame";
import { T } from "./i18n";
import { Icon } from "./icons";
import { hasLines, wholePatch } from "./patch";
import { storedTheme } from "./Theme";
import type { FileDiff, TaskDiff } from "./types";
import { Prose, useSay } from "./ui";

const PatchView = lazy(() => import("./PatchView"));
const CodeView = lazy(() => import("./CodeView"));
const COLOURED = 400_000; // characters; a longer text is shown without colours

function Code({ path, text }: { path: string; text: string }) {
  const plain = <pre className="rawpatch">{text}</pre>;
  return text.length > COLOURED ? plain : <Safe key={text} patch={text}><Suspense fallback={plain}><CodeView path={path} text={text} theme={storedTheme()} /></Suspense></Safe>;
}
/** The text of a web page: read as bytes and shown as text, never as a page of its own. */
function PageText({ path, url }: { path: string; url: string }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let here = true;
    setText(null); setError("");
    fetch(url, { cache: "no-store" }).then(async (r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.text(); }).then((t) => { if (here) setText(t); }, (err: Error) => { if (here) setError(err.message); });
    return () => { here = false; };
  }, [url]);
  return error ? <p className="err">{error}</p> : text === null ? <p className="h">{T("正在读取…", "Loading…")}</p> : <Code path={path} text={text} />;
}

function Picture({ src, name, onBroken }: { src: string; name: string; onBroken: () => void }) {
  const [large, setLarge] = useState(false);
  const [sized, setSized] = useState("");
  return <figure className={`look ${large ? "large" : ""}`}><button type="button" aria-pressed={large} title={large ? T("缩到放得下", "Fit the window") : T("按原大小看", "See it in full size")} onClick={() => setLarge(!large)}>
    <img src={src} alt={name} onError={onBroken} onLoad={(e) => setSized(`${e.currentTarget.naturalWidth} × ${e.currentTarget.naturalHeight}`)} /></button>{sized && <figcaption>{sized}</figcaption>}</figure>;
}

/** Agents write these files, and a script in this page is the operator: a file's own content comes in as text, and a web
    page runs only in a frame without an origin. */
function Content({ source, was, info, mode, face, load, again, onOpen }: {
  source: Source; was: boolean; info: Info; mode: string; face: string; load: () => void; again: () => void; onOpen: (path: string) => void;
}) {
  const [broken, setBroken] = useState(false);
  const raw = address("raw", source, was);
  const say = (zh: string, en: string, get = true) => <div className="nothing"><p>{T(zh, en)}</p>{get && <button type="button" onClick={load}><Icon name="get" />{T("下载", "Download")}</button>}</div>;
  if (info.kind === "symlink") return say("这是一个指向别处的链接。", "This is a link to another file.", false);
  if (info.kind === "lfs") return say("仓库里只有指针，文件本身在 Git LFS 服务器上。", "The repository holds a pointer; the file itself is on a Git LFS server.", false);
  if (info.too_large) return say(`文件有 ${size(info.size)}，太大了，下载后再看。`, `The file is ${size(info.size)}, too large to show. Download it instead.`);
  if (broken) return say("浏览器打不开这个文件，下载后再看。", "The browser cannot show this file. Download it instead.");
  const bad = () => setBroken(true);
  switch (info.kind) {
    case "image": return <Picture src={raw} name={source.path} onBroken={bad} />;
    case "pdf": return <iframe src={raw} title={source.path} />;
    case "audio": return <figure className="look"><audio controls preload="metadata" src={raw} onError={bad} /></figure>;
    case "video": return <figure className="look"><video controls playsInline preload="metadata" src={raw} onError={bad} /></figure>;
    case "page": return face === "text" ? <PageText path={source.path} url={raw} /> : <iframe key={mode} className="page" sandbox={mode === "static" ? "" : "allow-scripts"} referrerPolicy="no-referrer" src={address("page", source, was, { mode })} title={source.path} />;
    case "office": return info.converted ? <iframe src={address("office", source, was)} title={source.path} />
      : info.reason && info.reason !== "not_connected" ? info.reason === "timeout" ? say("转换超时，下载后再看。", "Converting it took too long. Download it instead.") : info.reason === "busy" ? say("正在转换别的文件，稍后再试。", "Another file is being converted. Try again shortly.") : say("这个文件转换不了，下载后再看。", "This file could not be converted. Download it instead.")
        : PHONE ? say("还不能预览 Office 文件，要先在电脑上装好。下载后再看。", "Office files have no preview yet: it is set up on the computer. Download it instead.") : <div className="nothing"><Office onReady={again} /></div>;
    case "markdown": return face === "text" ? <Code path={source.path} text={info.text ?? ""} /> : <div className="paper"><Prose doc text={info.text ?? ""} file={{ path: source.path, open: onOpen, picture: (path) => address("raw", { ...source, path, oldPath: undefined }, was) }} /></div>;
    case "text": return <Code path={source.path} text={info.text ?? ""} />;
    default: return say("这种文件不能直接看，下载后再看。", "This kind of file has no preview. Download it instead.");
  }
}

/** What changed in this one file, in the attempt it comes from. */
function useTaskPatch(source: Source, wanted: boolean): FileDiff | null {
  const [found, setFound] = useState<FileDiff | null>(null);
  const url = source.taskId && `/api/live/tasks/${q(source.taskId)}/diff?project_id=${q(source.projectId)}${source.attemptNo ? `&attempt_no=${source.attemptNo}` : ""}`;
  useEffect(() => {
    if (!wanted || !url) return;
    let here = true;
    api<TaskDiff>(url).then((d) => { if (here) setFound(d.files.find((f) => f.path === source.path) ?? null); }, () => undefined);
    return () => { here = false; };
  }, [url, wanted, source.path]);
  return found;
}

const editors = new Map<string, Promise<string | null>>();
/** The editor that can open the project's own files on this computer; null: none, or the page is open on another one. */
function useEditor(projectId: string): string | null {
  const [name, setName] = useState<string | null>(null);
  useEffect(() => {
    if (PHONE) return;
    let here = true;
    if (!editors.has(projectId)) editors.set(projectId, api<{ editor: string | null }>(`/api/live/projects/${q(projectId)}/folder`).then((r) => r.editor ?? null, () => { editors.delete(projectId); return null; }));
    editors.get(projectId)!.then((found) => { if (here) setName(found); });
    return () => { here = false; };
  }, [projectId]);
  return name;
}

export interface FileActs { open: (source: Source) => void; compare: (source: Source) => void; ask: (path: string) => void }
/** `diff`: how the newest code differs from the main branch in this file, for a file of the newest code. `stamp`: read it again when this changes. */
export function FileView({ source, was = false, diff, stamp, from, acts }: { source: Source; was?: boolean; diff?: FileDiff; stamp: string; from?: string; acts: FileActs }) {
  const newest = !source.taskId && source.ref !== "main";
  const status = source.taskId ? source.status : newest ? diff?.status : undefined;
  const old = was || status === "D";
  const from2 = newest && diff ? { ...source, oldPath: diff.old_path } : source;
  const changed = !was && (status === "M" || status === "R");
  const say = useSay();
  const [picked, setPicked] = useState<string | null>(null);
  const [mode, setMode] = useState("offline");
  const [info, setInfo] = useState<Info | null>(null);
  const [error, setError] = useState("");
  const [turn, setTurn] = useState(0);
  const url = address("info", from2, old);
  useEffect(() => { setInfo(null); setError(""); }, [url]);
  useEffect(() => {
    let live = true;
    api<Info>(url).then((r) => { if (live) { setInfo((now) => (JSON.stringify(now) === JSON.stringify(r) ? now : r)); setError(""); } }, (err: ApiError) => { if (live) setError(err.message); });
    return () => { live = false; };
  }, [url, turn, stamp]);
  const kind = info?.kind ?? "", laidOut = kind === "markdown" || kind === "page", words = (laidOut || kind === "text") && !info?.too_large;
  const own = useTaskPatch(source, changed && words);
  const patch = source.taskId ? own : diff;
  const faces = !words ? [] : [laidOut && { value: "view", name: T("预览", "Preview") }, { value: "text", name: laidOut ? T("源码", "Source") : T("内容", "Content") }, changed && patch && hasLines(patch.patch) && { value: "diff", name: T("改动", "Changes") }].flatMap((f) => (f ? [f] : []));
  const face = faces.find((f) => f.value === picked)?.value ?? faces[0]?.value ?? "";
  const load = () => Object.assign(document.createElement("a"), { href: address("raw", from2, old, { download: "true" }), download: "" }).click();
  const tag = was ? T("改动前", "Before") : status === "A" ? T("新文件", "New") : status === "D" ? T("删掉了", "Deleted") : changed ? T("改过", "Changed") : source.ref === "main" ? T("主分支", "Main branch") : null;
  const notes: ReactNode[] = kind === "page" && face === "view" ? [
    mode !== "online" && info!.external && T("页面用到了网上的内容，联网后才显示。", "The page uses content from the web, shown only with network."),
    !!info!.missing?.length && T(`缺少文件：${info!.missing.join("、")}`, `Missing files: ${info!.missing.join(", ")}`)].filter(Boolean) : [];
  const editor = useEditor(source.projectId);
  const edit = () => api<{ editor: string; same: boolean | null }>(`/api/live/projects/${q(source.projectId)}/folder/edit`, "POST", { path: source.path, oid: info?.oid }).then(
    (r) => { if (r.same === false) say(T("打开的是你文件夹里的那份，和这里看到的不一样", "This opened the copy in your folder, which differs from what is shown here")); }, (err: Error) => say(err.message, true));
  return <section className="fileview" aria-label={source.path}>
    <div className="filebar"><span className="where" title={source.path}><Path path={source.path} /></span>{tag && <span className="tag" title={from}>{tag}</span>}<small>{info ? size(info.size) : ""}</small><span className="gap" />
      {kind === "page" && face === "view" && !info!.too_large && <Select ghost value={mode} onChange={(e) => setMode(e.target.value)} aria-label={T("网页怎么运行", "How the page runs")}>
        <option value="offline">{T("运行脚本，不联网", "Run scripts, no network")}</option><option value="static">{T("不运行脚本", "No scripts")}</option>{!PHONE && <option value="online">{T("运行脚本，可以联网", "Run scripts, with network")}</option>}</Select>}
      {faces.length > 1 && <Segments label={T("怎么看", "How to show it")} value={face} onPick={setPicked} options={faces} />}
      {changed && kind !== "text" && info && <Tip text={T("左右对比改动前后", "Before and after, side by side")}><button type="button" className="ghost only" aria-label={T("左右对比改动前后", "Before and after, side by side")} onClick={() => acts.compare(from2)}><Icon name="halves" /></button></Tip>}
      <Menu align="end" trigger={<button type="button" className="ghost only" aria-label={T("这个文件", "This file")}><Icon name="more" /></button>} entries={[
        !old && { id: "ask", label: T("让 Agent 改这个文件", "Have an agent change this file"), icon: <Icon name="ask" />, onPick: () => acts.ask(source.path) },
        !old && editor !== null && (words || kind === "text") && { id: "edit", label: T(/^[A-Z]/.test(editor) ? `用 ${editor} 打开` : `用${editor}打开`, `Open in ${editor}`), icon: <Icon name="code" />, onPick: edit },
        { id: "get", label: T("下载", "Download"), icon: <Icon name="get" />, onPick: load }]} /></div>
    {notes.map((note, i) => <p key={i} className="filenote">{note}</p>)}
    <div className={`filebody ${["pdf", "office"].includes(kind) || (kind === "page" && face === "view") ? "frame" : ""}`}>{error ? <p className="err">{error}</p> : !info ? <p className="h">{T("正在读取…", "Loading…")}</p>
      : face === "diff" && patch ? <Safe key={patch.patch} patch={patch.patch}><Suspense fallback={<pre className="rawpatch">{patch.patch}</pre>}><PatchView patch={wholePatch(patch.patch, patch.truncated)} split={false} theme={storedTheme()} /></Suspense></Safe>
        : <Content key={url} source={from2} was={old} info={info} mode={mode} face={face} load={load} again={() => setTurn((n) => n + 1)}
          onOpen={(path) => acts.open({ ...source, path, oldPath: undefined, status: undefined, ...(was && newest ? { ref: "main" } : {}) })} />}</div>
  </section>;
}
