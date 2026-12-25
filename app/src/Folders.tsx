import { useEffect, useState } from "react";
import { api, q } from "./api";
import { T } from "./i18n";
import { Icon } from "./ui";

export interface Listing { path: string; parent: string | null; git: boolean; wide?: boolean; home: string; drives: string[]; folders: { name: string; git: boolean }[] }
/** Pick a folder on this computer by clicking through it. */
export function Folders({ start, label, onPick, onClose }: { start: string; label: string; onPick: (path: string) => void; onClose: () => void }) {
  const [at, setAt] = useState(start);
  const [list, setList] = useState<Listing | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let here = true;
    api<Listing>(`/api/live/folders?path=${q(at)}`).then((l) => { if (here) { setList(l); setError(""); } }, (err: Error) => {
      if (!here) return;
      if (!list && at) setAt(""); else setError(err.message); // a half-typed path: begin at home
    });
    return () => { here = false; };
  }, [at]);
  if (!list) return <p className="h">{error || T("正在读取文件夹…", "Reading folders…")}</p>;
  const into = (name: string) => setAt(`${list.path.replace(/[\\/]$/, "")}${list.path.includes("\\") ? "\\" : "/"}${name}`);
  return <div className="browse"><div className="at"><button type="button" className="ghost" disabled={!list.parent} onClick={() => setAt(list.parent!)} aria-label={T("上一层", "Up")} title={T("上一层", "Up")}><Icon name="up" /></button><b title={list.path}>{list.path.split(/[\\/]/).filter(Boolean).pop() ?? list.path}{list.git && <small>Git</small>}</b>
    {list.drives.length > 1 && list.drives.map((d) => <button type="button" key={d} className="ghost" onClick={() => setAt(d)}>{d.replace(/[\\/]$/, "")}</button>)}</div>
    {error && <p className="err" role="alert">{error}</p>}
    <div className="rows">{list.folders.map((f) => <button type="button" key={f.name} onClick={() => into(f.name)}><Icon name={f.git ? "branch" : "folder"} />{f.name}{f.git && <small>Git</small>}</button>)}
      {!list.folders.length && <p className="h">{T("里面没有别的文件夹", "No folders inside")}</p>}</div>
    {list.wide && <p className="h">{T("主目录和整个磁盘不能当成一个项目，点进去选放代码的文件夹。", "A home folder or a whole drive cannot be a project. Go into the folder that holds the code.")}</p>}
    <div className="acts"><button type="button" className="pri" disabled={list.wide} onClick={() => onPick(list.path)}>{label}</button><button type="button" className="ghost" onClick={onClose}>{T("取消", "Cancel")}</button></div></div>;
}
