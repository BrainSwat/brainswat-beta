import { createContext, useContext, useEffect, useState } from "react";
import { api, q } from "./api";
import { canShow, lookOf, nameOf } from "./fileKind";
import { T } from "./i18n";
import { Prose } from "./ui";

/** A file of a task's attempt (before and after it) or of one of the project's branches. */
export interface Source { projectId: string; path: string; oldPath?: string; status?: string; taskId?: string; attemptNo?: number; ref?: "integration" | "main" }
export interface Info { kind: string; size: number; oid?: string; limit: number; too_large?: boolean; text?: string; converted?: boolean; reason?: string; external?: boolean; missing?: string[] }

export const size = (n: number) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

/** Where the server has it; `was`: as it was before the change. */
export function address(what: string, s: Source, was: boolean, more: Record<string, string> = {}): string {
  const p = new URLSearchParams({ project_id: s.projectId, path: was && s.oldPath ? s.oldPath : s.path, ...more });
  if (s.taskId) { p.set("task_id", s.taskId); p.set("side", was ? "before" : "after"); if (s.attemptNo) p.set("attempt_no", String(s.attemptNo)); } else { p.set("ref", s.ref ?? "integration"); if (was) p.set("side", "before"); }
  return `/api/live/files/${what}?${p}`;
}

/** Opens a file in the middle of the window: to be replaced by the next one, or to keep. */
export const OpenFile = createContext<(source: Source, keep?: boolean) => void>(() => undefined);

/** What an agent says. Its pictures and links lead to files of the project, or of the attempt it speaks about. */
export function Said({ text, source }: { text: string; source: Omit<Source, "path"> }) {
  const open = useContext(OpenFile);
  return <Prose text={text} file={{ path: "", open: (path) => open({ ...source, path }), picture: (path) => address("raw", { ...source, path }, false) }} />;
}

/** The beginning of a new document, laid out; the whole of it on a click. */
function Page({ source, onOpen }: { source: Source; onOpen: (source: Source) => void }) {
  const [text, setText] = useState<string | null>(null);
  const url = address("info", source, false);
  useEffect(() => { let here = true; api<Info>(url).then((i) => { if (here) setText(i.text ?? ""); }, () => undefined); return () => { here = false; }; }, [url]);
  return <figure className="page"><figcaption><button type="button" className="link" onClick={() => onOpen(source)}>{nameOf(source.path)}</button></figcaption>
    {!!text && <div className="peek" inert><Prose doc text={text.slice(0, 1500)} file={{ path: source.path, open: (path) => onOpen({ ...source, path }), picture: (path) => address("raw", { ...source, path }, false) }} /></div>}
    <button type="button" className="ghost" onClick={() => onOpen(source)}>{T("看全文", "Read it all")}</button></figure>;
}

const INLINE = 8;
/** What came out of the work, in the conversation itself: pictures, sound, films and new documents; the rest by name. */
export function Gallery({ files }: { files: (Source & { title?: string })[] }) {
  const setOpen = useContext(OpenFile);
  const [broken, setBroken] = useState<string[]>([]); // what the browser cannot show goes to the names
  const id = (f: Source) => `${f.taskId}/${f.path}`;
  const bad = (f: Source) => () => setBroken((now) => [...now, id(f)]);
  const shown = files.filter((f) => canShow(f.path));
  const media = shown.filter((f) => ["image", "audio", "video"].includes(lookOf(f.path)) && !broken.includes(id(f))).slice(0, INLINE);
  const pages = shown.filter((f) => lookOf(f.path) === "text" && f.status === "A").slice(0, 2);
  const rest = shown.filter((f) => !media.includes(f) && !pages.includes(f));
  const of = (kind: string) => media.filter((f) => lookOf(f.path) === kind);
  const name = (f: Source & { title?: string }) => <figcaption><button type="button" className="link" title={[f.path, f.title].filter(Boolean).join(" · ")} onClick={() => setOpen(f)}>{nameOf(f.path)}</button></figcaption>;
  if (!shown.length) return null;
  return <div className="gallery">
    {of("image").length > 0 && <div className={`pics ${of("image").length === 1 ? "one" : ""}`}>{of("image").map((f) => <figure key={id(f)}>
      <button type="button" className="pic" title={T("放大看", "Look closer")} onClick={() => setOpen(f)}><img src={address("raw", f, false)} alt={nameOf(f.path)} loading="lazy" onError={bad(f)} /></button>{name(f)}</figure>)}</div>}
    {of("video").map((f) => <figure key={id(f)}><video controls playsInline preload="metadata" src={address("raw", f, false)} onError={bad(f)} />{name(f)}</figure>)}
    {of("audio").map((f) => <figure key={id(f)} className="sound">{name(f)}<audio controls preload="metadata" src={address("raw", f, false)} onError={bad(f)} /></figure>)}
    {pages.map((f) => <Page key={id(f)} source={f} onOpen={(f) => setOpen(f)} />)}
    {rest.length > 0 && <div className="outs">{rest.slice(0, 12).map((f) => <button type="button" key={id(f)} title={[f.path, f.title].filter(Boolean).join(" · ")} onClick={() => setOpen(f)}>{nameOf(f.path)}</button>)}
      {rest.length > 12 && <span className="h">{T(`还有 ${rest.length - 12} 个`, `${rest.length - 12} more`)}</span>}</div>}</div>;
}

/** What a batch made, under the line that says it is finished. */
export function Outputs({ projectId, runId }: { projectId: string; runId: string }) {
  const [files, setFiles] = useState<{ task_id: string; attempt_no: number; path: string; title: string; change_type?: string }[]>([]);
  useEffect(() => { api<{ files: typeof files }>(`/api/live/files/outputs?project_id=${q(projectId)}&run_id=${q(runId)}`).then((r) => setFiles(r.files), () => undefined); }, [projectId, runId]);
  return <Gallery files={files.map((f) => ({ projectId, taskId: f.task_id, attemptNo: f.attempt_no, path: f.path, title: f.title, status: f.change_type ?? "M" }))} />;
}
