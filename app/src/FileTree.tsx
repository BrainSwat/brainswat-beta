// The project's files, as a list to open them from.
import { useEffect, useState } from "react";
import type { Source } from "./Files";
import { size } from "./Files";
import { api, q } from "./api";
import { Segments } from "./controls";
import { lookOf, type Look } from "./fileKind";
import { T } from "./i18n";
import { Icon, type IconName } from "./icons";
import type { FileDiff, TaskDiff } from "./types";

/** What the newest code changed against the main branch, by path; asked for only while somebody looks at files. */
export function useChanged(projectId: string | null, commit: string | null, wanted: boolean): Map<string, FileDiff> {
  const [read, setRead] = useState<{ of: string; files: Map<string, FileDiff> }>({ of: "", files: new Map() });
  useEffect(() => {
    if (!projectId || !wanted) return;
    let here = true;
    const put = (files: FileDiff[]) => { if (here) setRead({ of: projectId, files: new Map(files.map((f) => [f.path, f])) }); };
    api<TaskDiff>(`/api/live/projects/${q(projectId)}/integration/diff`).then((d) => put(d.files), () => put([]));
    return () => { here = false; };
  }, [projectId, commit, wanted]);
  return read.of === projectId ? read.files : NONE;
}
const NONE = new Map<string, FileDiff>();

const ICONS: Record<Look, IconName> = { image: "picture", audio: "sound", video: "film", page: "net", pdf: "file", office: "file", text: "file", other: "code" };
export const FileIcon = ({ path, size: s = 14 }: { path: string; size?: number }) => <Icon name={ICONS[lookOf(path)]} size={s} />;

interface Entry { name: string; type: string; size?: number }
interface Folder { entries: Entry[]; truncated: boolean }
interface Looks { projectId: string; branch: "integration" | "main"; stamp: string; on: string | null; changed: Map<string, FileDiff>; onOpen: (source: Source, keep: boolean) => void }

function Rows({ folder, depth, looks }: { folder: string; depth: number; looks: Looks }) {
  const { projectId, branch, stamp, on, changed, onOpen } = looks;
  const [data, setData] = useState<Folder | null>(null);
  const [error, setError] = useState("");
  const [open, setOpen] = useState<string[]>([]);
  useEffect(() => {
    let here = true;
    api<Folder>(`/api/live/files/tree?project_id=${q(projectId)}&ref=${branch}&folder=${q(folder)}`).then((r) => { if (here) { setData(r); setError(""); } }, (err: Error) => { if (here) setError(err.message); });
    return () => { here = false; };
  }, [projectId, branch, folder, stamp]);
  const inset = { paddingLeft: 10 + depth * 14 };
  if (error) return <p className="err" style={inset}>{error}</p>;
  if (!data) return <p className="h" style={inset}>{T("正在读取…", "Loading…")}</p>;
  if (!data.entries.length) return <p className="h" style={inset}>{T("这个文件夹是空的。", "This folder is empty.")}</p>;
  const paths = branch === "integration" ? [...changed.keys()] : [];
  return <>{data.entries.map((e) => {
    const path = folder ? `${folder}/${e.name}` : e.name;
    if (e.type === "folder") {
      const shown = open.includes(e.name);
      return <div key={e.name}><button type="button" className="leaf dir" style={inset} aria-expanded={shown} title={path} onClick={() => setOpen(shown ? open.filter((x) => x !== e.name) : [...open, e.name])}><Icon name="into" size={14} /><span>{e.name}</span>
        {!shown && paths.some((p) => p.startsWith(`${path}/`)) && <i className="dot" title={T("里面有改动", "Something in it changed")} />}</button>{shown && <Rows folder={path} depth={depth + 1} looks={looks} />}</div>;
    }
    const mark = branch === "integration" ? changed.get(path)?.status : undefined;
    const source: Source = { projectId, ref: branch, path };
    return <button key={e.name} type="button" className={`leaf ${on === path ? "on" : ""}`} style={inset} disabled={e.type !== "file"} title={e.size == null ? path : `${path}\n${size(e.size)}`} onClick={() => onOpen(source, false)} onDoubleClick={() => onOpen(source, true)}>
      <FileIcon path={path} /><span>{e.name}</span>{mark && <em>{mark === "A" || mark === "C" ? T("新", "new") : T("改", "edited")}</em>}</button>;
  })}{data.truncated && <p className="h" style={inset}>{T("文件太多，没有全部列出。", "Too many files; not all are listed.")}</p>}</>;
}

/** One click opens a file for a look, a second one keeps it. `on`: the file in front, when it is one of these. */
export function FileTree({ projectId, stamp, on, changed, onOpen }: { projectId: string; stamp: string; on: Source | null; changed: Map<string, FileDiff>; onOpen: (source: Source, keep: boolean) => void }) {
  const [branch, setBranch] = useState<"integration" | "main">("integration");
  const front = on && !on.taskId && (on.ref ?? "integration") === branch ? on.path : null;
  return <div className="files"><Segments label={T("哪一份代码", "Which code")} value={branch} onPick={setBranch} options={[
    { value: "integration", name: T("最新", "Newest"), hint: T("Agent 的最新代码", "Agents' newest code") }, { value: "main", name: T("主分支", "Main branch"), hint: T("交付以后的代码", "What has been delivered") }]} />
    <Rows key={`${projectId} ${branch}`} folder="" depth={0} looks={{ projectId, branch, stamp, on: front, changed, onOpen }} /></div>;
}
