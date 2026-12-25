import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import { T } from "./i18n";
import { ARRIVED, takeArrived } from "./arrived";
import { Icon } from "./ui";

/** Calls `take` with every set of paths the window program leaves, also those from before this part was shown. Null leaves them to another part. */
export function useArrived(take: ((paths: string[]) => void) | null): void {
  const now = useRef(take);
  now.current = take;
  useEffect(() => {
    const look = () => { const paths = now.current && takeArrived(); if (paths) now.current!(paths); };
    look();
    window.addEventListener(ARRIVED, look);
    return () => window.removeEventListener(ARRIVED, look);
  }, []);
}

/** The ways to find a folder on this computer: the system's own dialog where the server can show it to whoever looks at this page, and the list in the page. */
export function ChooseFolder({ dialog, start, main, onPick, onBrowse }: { dialog: boolean; start: string; main: boolean; onPick: (path: string) => void; onBrowse: () => void }) {
  const [asking, setAsking] = useState<AbortController | null>(null);
  const [error, setError] = useState("");
  const left = useRef<AbortController | null>(null);
  useEffect(() => () => left.current?.abort(), []); // leaving the form closes the dialog too
  if (!dialog) return <button type="button" className="btn pick" onClick={onBrowse}><Icon name="folder" />{T("浏览这台电脑的文件夹…", "Browse this computer's folders…")}</button>;
  const choose = async () => {
    const mine = left.current = new AbortController();
    setAsking(mine); setError("");
    try {
      const { path } = await api<{ path: string | null }>("/api/live/folder-dialog", "POST", { start }, mine.signal);
      if (path && !mine.signal.aborted) onPick(path);
    } catch (err) {
      if (!mine.signal.aborted) setError((err as Error).message);
    } finally { setAsking(null); }
  };
  return <><div className="acts ways"><button type="button" className={`btn pick ${main ? "pri" : ""}`} disabled={asking !== null} onClick={() => void choose()}><Icon name="folder" />{asking ? T("请在弹出的窗口里选…", "Choose it in the window that opened…") : T("选择文件夹…", "Choose a folder…")}</button>
    {asking ? <button type="button" className="ghost" onClick={() => asking.abort()}>{T("取消", "Cancel")}</button> : <button type="button" className="ghost" onClick={onBrowse}>{T("在页面里浏览", "Browse here")}</button>}</div>
    {error && <p className="err" role="alert">{error}</p>}</>;
}
