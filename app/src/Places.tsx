import { useEffect, useRef, useState } from "react";
import { ApiError, api, pause, q } from "./api";
import { Connections, GitHub, RepoPicker, type useGitHub } from "./Connect";
import { Folders, type Listing } from "./Folders";
import { T } from "./i18n";
import { ChooseFolder, useArrived } from "./OpenFolder";
import type { Arrived } from "./arrived";
import { canOpen, isAddress, newKey, openingLine, rowProblem, withFound, type Row } from "./placeText";
import type { CheckedPlace, ImportJob } from "./types";
import { Icon } from "./ui";
import { Select } from "./controls";

const inside = (folder: string, name: string) => { const sep = folder.includes("\\") ? "\\" : "/"; return folder.replace(/[\\/]$/, "") + sep + name.replaceAll("/", sep); };
/** What a folder is called, for a project opened from the repositories in it. */
const lastPart = (place: string) => place.replace(/[\\/]+$/, "").split(/[\\/:]/).pop()!.replace(/\.git$/, "");

/** The opening as the server sees it; a connection lost for a moment does not end the waiting. */
async function stateOf(jobId: string): Promise<ImportJob> {
  for (let tries = 0; ; tries += 1) {
    try { return (await api<{ job: ImportJob }>(`/api/live/source-imports/${q(jobId)}`)).job; } catch (err) {
      if (err instanceof ApiError || tries > 9) throw err;
      await pause(2000);
    }
  }
}

function PlaceRow({ row, problem, line, repositories, disabled, onName, onBranch, onPlace, onSplit, onRemove, onLogin }: {
  row: Row; problem: string | null; line: ReturnType<typeof openingLine>; repositories: string[]; disabled: boolean; onName: (name: string) => void;
  onBranch: (branch: string) => void; onPlace: (place: string) => void; onSplit: () => void; onRemove: () => void; onLogin: () => void;
}) {
  const [place, setPlace] = useState(row.place);
  const { found } = row;
  const at = found?.url ?? found?.path ?? row.place;
  const wrong = Boolean(found?.error) || line?.tone === "bad"; // the place itself: it can be corrected and looked at again
  const branch = found?.branch ?? "";
  const branches = found?.branches?.includes(branch) ? found.branches : [branch, ...(found?.branches ?? [])];
  return <li>
    <div className="titled"><Icon name={found?.kind === "folder" ? "folder" : "branch"} />
      <input type="text" value={row.folder} disabled={disabled || !found} spellCheck={false} onChange={(e) => onName(e.target.value)}
        aria-label={T(`${at} 在项目里的文件夹名`, `Folder name in the project for ${at}`)} title={T("在项目里的文件夹名", "Folder name in the project")} />
      <button type="button" className="ghost" disabled={disabled} onClick={onRemove} aria-label={T(`去掉 ${row.folder || at}`, `Remove ${row.folder || at}`)} title={T("去掉", "Remove")}><Icon name="close" /></button></div>
    {wrong && !disabled ? <form className="fix" onSubmit={(e) => { e.preventDefault(); if (place.trim()) onPlace(place.trim()); }}>
      <input type="text" value={place} onChange={(e) => setPlace(e.target.value)} aria-label={T("在哪里", "Where it is")} /><button>{T("再看一次", "Check again")}</button></form>
      : <p className="h at">{at}</p>}
    {branches.length > 1 ? <label className="h">{T("分支", "Branch")}<Select value={branch} disabled={disabled} onChange={(e) => onBranch(e.target.value)}>{branches.map((b) => <option key={b}>{b}</option>)}</Select></label>
      : !wrong && branch && <p className="h">{T(`分支 ${branch}`, `Branch ${branch}`)}</p>}
    {found?.warnings.map((text) => <div key={text} className="st wait"><i /><span>{text}</span></div>)}
    {!found && <div className="st run"><i /><span>{T("正在看…", "Looking…")}</span></div>}
    {problem && <p className="err" role="alert">{problem}</p>}
    {line && (line.tone === "bad" ? <p className="err" role="alert">{line.text}</p> : <div className={`st ${line.tone}`}><i /><span>{line.text}</span></div>)}
    {wrong && !disabled && isAddress(row.place) && <p className="h">{T("私有仓库？", "A private repository? ")}<button type="button" className="link" onClick={onLogin}>{T("连接 GitHub 或保存访问令牌", "Connect GitHub or save an access token")}</button></p>}
    {repositories.length > 0 && !disabled && <div className="split">{!found?.repositories && <p className="h">{T(`里面有 ${repositories.length} 个 Git 仓库。作为一个文件夹打开，它们的提交历史不会带过来。`, `It holds ${repositories.length} Git ${repositories.length === 1 ? "repository" : "repositories"}. Opened as one folder, their commit history does not come along.`)}</p>}
      <div className="acts"><button type="button" onClick={onSplit}>{T("各自保留历史（推荐）", "Keep each one's history (recommended)")}</button></div></div>}
  </li>;
}

/** Open one project from several places: each becomes a folder of its own, side by side. */
export function SeveralPlaces({ start, name: proposed, dialog, github, elsewhere, onMade, onBack }: {
  start: string[]; name?: string; dialog: boolean; github: ReturnType<typeof useGitHub>; elsewhere: boolean; onMade: (projectId: string) => Promise<void>; onBack: (place: string) => void;
}) {
  const [rows, setRows] = useState<Row[]>([]);
  const [holds, setHolds] = useState<Record<number, string[]>>({}); // the repositories found inside a folder, by row
  const [name, setName] = useState(proposed ?? "");
  const [named, setNamed] = useState(Boolean(proposed));
  const [adding, setAdding] = useState(start.length < 2);
  const [from, setFrom] = useState<"here" | "github">("here");
  const [text, setText] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [job, setJob] = useState<ImportJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [links, setLinks] = useState<number | null>(null); // the row a login is being set up for
  const [since, setSince] = useState(0);
  const next = useRef(1);
  const attempt = useRef(0);
  const sending = useRef({ what: "", key: "" }); // a click whose answer was lost asks for the same opening again
  useEffect(() => { if (!busy) { setSince(0); return; } const timer = setInterval(() => setSince((n) => n + 1), 1000); return () => clearInterval(timer); }, [busy]);

  const change = (key: number, patch: Partial<Row>) => { setJob(null); setError(""); setRows((now) => now.map((row) => (row.key === key ? { ...row, ...patch } : row))); };
  const look = async (asked: { key: number; place: string; branch?: string }[]) => {
    let answers: CheckedPlace[];
    try {
      answers = (await api<{ places: CheckedPlace[] }>("/api/live/source-imports/check", "POST", { places: asked.map(({ place, branch }) => ({ place, ...(branch ? { branch } : {}) })) })).places;
    } catch (err) {
      answers = asked.map(({ place }) => ({ place, kind: null, folder: "", branch: null, warnings: [], error: (err as Error).message }));
    }
    const found = new Map(asked.flatMap(({ key }, i) => (answers[i] ? [[key, answers[i]] as const] : [])));
    setRows((now) => withFound(now, found));
    for (const [key, at] of found) if (at.repositories) setHolds((now) => ({ ...now, [key]: at.repositories!.map((name) => inside(at.path ?? at.place, name)) }));
    else if (at.kind === "folder" || (!at.kind && !isAddress(at.place))) {
      api<Listing>(`/api/live/folders?path=${q(at.path ?? at.place)}`).then((l) => setHolds((now) => ({ ...now, [key]: l.folders.filter((f) => f.git).map((f) => inside(l.path, f.name)) })), () => undefined);
    }
  };
  const add = (places: string[]) => {
    const fresh = places.map((place) => ({ key: next.current++, place, folder: "", named: false, found: null }));
    setJob(null); setError(""); setText(""); setBrowsing(false);
    setRows((now) => [...now, ...fresh]);
    if (rows.length + fresh.length > 1) setAdding(false);
    void look(fresh);
  };
  const begun = useRef(false);
  useEffect(() => { if (!begun.current) { begun.current = true; if (start.length) add(start); } }, []);
  useArrived((paths) => { // dropped on the window: more places
    if (busy) setError(T("正在打开，好了以后再放一次。", "The project is being opened. Try again when that is done."));
    else void api<Arrived>("/api/live/folders/arrived", "POST", { paths }).then((now) => add(now.folders), (err: Error) => setError(err.message));
  });
  const again = (key: number, place: string, branch?: string) => { change(key, { place, found: null }); setHolds((now) => ({ ...now, [key]: [] })); void look([{ key, place, branch }]); };
  const remove = (row: Row) => {
    const left = rows.filter((other) => other !== row);
    if (left.length === 1 && rows.length === 2 && left[0]!.found && !left[0]!.found.error) { onBack(left[0]!.place); return; } // one place: opened the simple way
    setJob(null); setError(""); setRows(left);
    if (left.length < 2) setAdding(true);
  };
  const split = (row: Row) => {
    if (!named) { setName(lastPart(row.place)); setNamed(true); }
    setRows((now) => now.filter((other) => other !== row));
    add(holds[row.key]!);
  };
  // Until it is typed, the project is called what its first folder is called.
  const title = named ? name : rows.find((row) => row.folder)?.folder ?? "";

  const open = async () => {
    const turn = ++attempt.current;
    const body = { name: title.trim(), sources: rows.map(({ place, folder, found }) => ({ place, folder, ...(found?.branch ? { branch: found.branch } : {}) })) };
    const what = JSON.stringify(body);
    if (sending.current.what !== what) sending.current = { what, key: newKey() };
    setBusy(true); setError(""); setJob(null); setAdding(false);
    try {
      let now = (await api<{ job: ImportJob }>("/api/live/source-imports", "POST", { ...body, idempotency_key: sending.current.key })).job;
      while (now.status !== "DONE" && now.status !== "FAILED") {
        if (turn === attempt.current) setJob(now);
        await pause(1000);
        now = await stateOf(now.job_id);
      }
      if (turn !== attempt.current) { // given up meanwhile: the project does not stay in the list
        if (now.project_id) await api(`/api/live/projects/${q(now.project_id)}/archive`, "POST", { archived: true }).catch(() => undefined);
        return;
      }
      sending.current = { what: "", key: "" };
      setJob(now);
      if (now.status === "DONE") return await onMade(now.project_id!);
      setError(now.message || T("项目没有打开，什么都没有留下。", "The project was not opened, and nothing of it was kept."));
    } catch (err) {
      if (turn === attempt.current) { setJob(null); setError((err as Error).message); }
    } finally { if (turn === attempt.current) setBusy(false); }
  };
  const giveUp = () => { attempt.current += 1; sending.current = { what: "", key: "" }; setBusy(false); setJob(null); };
  const failed = job?.status === "FAILED";
  const connected = github.status?.enabled && github.status.state === "connected";

  return <div className="start">
    <b>{T("几个地方，一个项目", "Several places, one project")}</b>
    <p className="h">{T("Agent 能同时看到所有地方，每个地方在项目里是一个文件夹。原来的文件不会被改动，交付时才会送回去。", "Agents see all places side by side, each in a folder of its own. Your files stay untouched until you deliver.")}</p>
    {rows.length > 0 && <ul className="places">{rows.map((row) => <PlaceRow key={row.key} row={row} problem={rowProblem(row, rows)} line={job && openingLine(job, row.folder)} repositories={holds[row.key] ?? []} disabled={busy}
      onName={(folder) => change(row.key, { folder, named: true })} onBranch={(branch) => again(row.key, row.place, branch)} onPlace={(place) => again(row.key, place)}
      onSplit={() => split(row)} onRemove={() => remove(row)} onLogin={() => setLinks(row.key)} />)}</ul>}
    {!busy && (adding ? <div className="adder">
      <label htmlFor="another">{rows.length ? T("还有哪里？", "Where is the next one?") : T("第一个地方在哪里？", "Where is the first one?")}</label>
      <div className="seg" role="group" aria-label={T("从哪里打开", "Open from")}>
        <button type="button" aria-pressed={from === "here"} onClick={() => setFrom("here")}>{T("本机或 Git 地址", "Here or a Git address")}</button>
        <button type="button" aria-pressed={from === "github"} onClick={() => { setFrom("github"); setBrowsing(false); }}>GitHub</button></div>
      {from === "github" ? connected ? <RepoPicker installUrl={github.status!.install_url} onPick={(repo) => add([repo.clone_url])} /> : <GitHub {...github} />
        : browsing ? <Folders start={isAddress(text) ? "" : text.trim()} label={T("加上这个文件夹", "Add this folder")} onClose={() => setBrowsing(false)} onPick={(path) => add([path])} />
          : <form onSubmit={(e) => { e.preventDefault(); const place = text.trim().replace(/^"(.*)"$/, "$1"); if (place) add([place]); }}><input id="another" type="text" autoFocus value={text} onChange={(e) => setText(e.target.value)} />
            <p className="h">{T("这台电脑上的文件夹，或者 Git 地址。", "A folder on this computer, or a Git address.")}{elsewhere && T("别的电脑上的文件夹只能单独打开。", " A folder on another computer can only be opened on its own.")}</p>
            <ChooseFolder dialog={dialog} main={false} start={isAddress(text) ? "" : text.trim()} onBrowse={() => setBrowsing(true)} onPick={(path) => add([path])} />
            <div className="acts"><button disabled={!text.trim()}>{T("加上", "Add")}</button></div></form>}
    </div> : <button type="button" className="btn pick" onClick={() => setAdding(true)}><Icon name="plus" />{T("再加一个地方", "Add another place")}</button>)}
    <form className="finish" onSubmit={(e) => { e.preventDefault(); if (canOpen(rows) && title.trim() && !busy) void open(); }}>
      {rows.length > 1 && <label>{T("项目名", "Project name")}<input type="text" value={title} maxLength={80} disabled={busy} onChange={(e) => { setNamed(true); setName(e.target.value); }} /></label>}
      {busy && <><div className="st run"><i /><span>{T("正在打开…", "Opening…")}{since >= 3 && ` ${since} ${T("秒", "s")}`}</span></div>
        {since >= 15 && <p className="h">{T("大的仓库要几分钟。", "A large repository takes minutes.")}</p>}</>}
      {error && <p className="err" role="alert">{error}</p>}
      {failed && job.sources.some((source) => source.state === "FAILED") && <p className="h">{T("改好或去掉上面标出的地方，再试一次。", "Fix or remove the place marked above, then try again.")}</p>}
      {rows.length > 1 && !busy && !failed && <p className="h">{T("打开以后暂时不能再加地方，请一次加全。", "A place cannot be added to an open project yet, so add them all now.")}</p>}
      {/* keyed: the same element, turned into the submit button while it is clicked, would open the project again */}
      <div className="acts">{busy ? <button key="stop" type="button" onClick={giveUp}>{T("不等了", "Stop waiting")}</button> : <>
        <button className="pri" disabled={!canOpen(rows) || !title.trim()}>{failed ? T("再试一次", "Try again") : T("打开项目", "Open project")}</button>
        <button type="button" className="ghost" onClick={() => onBack(rows[0]?.place ?? "")}>{T("只打开一个地方", "Open just one place")}</button></>}</div>
    </form>
    {links !== null && <Connections onClose={() => { const row = rows.find((r) => r.key === links); setLinks(null); void github.read(); if (row) again(row.key, row.place); }} />}
  </div>;
}
