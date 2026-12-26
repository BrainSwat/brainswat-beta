// The changes, as a tab of the middle: of one task, to approve it or to send it back, and of a whole batch before it is delivered.
import { Suspense, lazy, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ItemActions, agentName, itemDetail, type Desk } from "./Actions";
import { AgentMark } from "./Agent";
import { OpenFile, type Source } from "./Files";
import { Safe } from "./Safe";
import { ApiError, api, q } from "./api";
import { Segments, Select } from "./controls";
import { canShow } from "./fileKind";
import { T } from "./i18n";
import { Icon } from "./icons";
import { decisionFor } from "./Child";
import { Num, Path } from "./FileName";
import { byTask, hasLines, sums, wholePatch } from "./patch";
import { State } from "./State";
import { standOf } from "./TaskDialog";
import { plainTitle } from "./taskTalk";
import { storedTheme } from "./Theme";
import type { FileDiff, TaskDetail, TaskDiff } from "./types";
import { Prose } from "./ui";
import { UndoButton } from "./Undo";
import { canUndo, undoWord } from "./undoText";

const PatchView = lazy(() => import("./PatchView"));
const TAGS: Record<string, [string, string]> = { A: ["新文件", "new"], D: ["删掉了", "deleted"], R: ["改了名", "renamed"], C: ["复制来的", "copied"] };
const LONG = 400; // lines; more are drawn when asked for

function Change({ file, split, theme, onShow }: { file: FileDiff; split: boolean; theme: "system" | "light" | "dark"; onShow?: () => void }) {
  const [open, setOpen] = useState(file.additions + file.deletions <= LONG);
  const patch = wholePatch(file.patch, file.truncated);
  return <article className="change" data-file={file.path}>
    <h3><Icon name="file" size={14} /><Path path={file.path} />{TAGS[file.status] && <small>{T(...TAGS[file.status]!)}</small>}{file.old_path !== file.path && <small>{T(`原来是 ${file.old_path}`, `was ${file.old_path}`)}</small>}
      {onShow && <button type="button" className="ghost s" onClick={onShow}>{T("预览", "Preview")}</button>}<Num add={file.additions} del={file.deletions} /></h3>
    {!hasLines(file.patch) ? <p className="h">{file.patch || file.additions + file.deletions === 0 ? file.status === "R" ? T("内容没有变。", "Its content did not change.") : T("没有能逐行显示的内容，比如图片。", "Nothing that can be shown line by line, such as a picture.") : T("太长了，这里不显示。", "Too long to show here.")}</p>
      : open ? <Safe key={patch} patch={file.patch}><Suspense fallback={<pre className="rawpatch">{patch}</pre>}><PatchView patch={patch} split={split} theme={theme} /></Suspense></Safe>
        : <button type="button" className="ghost" onClick={() => setOpen(true)}>{T(`改了 ${file.additions + file.deletions} 行，点开看`, `${file.additions + file.deletions} changed lines: show them`)}</button>}
    {file.truncated && <p className="h">{T("后面太长，没有全部显示。", "The rest is too long to show here.")}</p>}
  </article>;
}

const WIDE = 600; // room for the list of files beside their changes, and for old and new beside each other
/** The frame both share: what it is about and its buttons above, the files on the left, their changes on the right. */
function Sheet({ title, sub, acts, note, diff, error, undo, sourceOf }: {
  title: string; sub: ReactNode; acts: ReactNode; note: ReactNode; diff: TaskDiff | null; error: string; undo?: (taskId: string, title: string) => ReactNode; sourceOf: (file: FileDiff) => Source | null;
}) {
  const open = useContext(OpenFile);
  const box = useRef<HTMLElement>(null);
  const [wide, setWide] = useState(true);
  useLayoutEffect(() => {
    const look = (width: number) => { if (width > 0) setWide(width >= WIDE); }; // out of sight it has none
    look(box.current!.clientWidth);
    const seer = new ResizeObserver(([e]) => look(e!.contentRect.width));
    seer.observe(box.current!);
    return () => seer.disconnect();
  }, []);
  const [split, setSplit] = useState(() => (localStorage.getItem("bswat-diff") === "split" ? "split" : "one"));
  const [picked, setPicked] = useState<{ key: string; path: string } | null>(null);
  const body = useRef<HTMLDivElement>(null);
  const groups = byTask(diff?.files ?? [], diff?.tasks);
  const all = sums(diff?.files ?? []);
  const jump = (key: string, path: string) => { setPicked({ key, path }); body.current?.querySelector(`[data-file="${CSS.escape(path)}"]`)?.scrollIntoView({ block: "start", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); };
  return <section ref={box} className={`changeset ${wide ? "" : "narrow"}`} aria-label={title}>
    <header><div className="grow"><h2>{title}</h2><p>{sub}{diff && <Num {...all} />}</p></div>{acts}</header>
    <div className="split">
      <aside aria-label={T("改了的文件", "Changed files")}>{diff && groups.map((g) => <div key={g.id || "all"} className="group"><h3>{g.title === null ? diff?.tasks?.length ? T("其他改动", "Other changes") : T(`${diff?.total_files ?? 0} 个文件`, `${diff?.total_files ?? 0} ${diff?.total_files === 1 ? "file" : "files"}`) : <><State is="ok" size={14} /><span>{plainTitle(g.title)}</span>{undo?.(g.id, plainTitle(g.title))}</>}</h3>
        {g.files.map((f) => { const key = `${g.id} ${f.path}`; return <button key={key} type="button" className={`changed ${picked?.key === key ? "on" : ""}`} title={f.path} onClick={() => jump(key, f.path)}><Path path={f.path} /><Num add={f.additions} del={f.deletions} /></button>; })}</div>)}</aside>
      <div className="changes" ref={body}>
        <div className="notebar"><div className="grow">{note}</div>{!wide && diff && diff.files.length > 1 && <Select ghost value={picked?.path ?? ""} aria-label={T("跳到哪个文件", "Go to a file")} onChange={(e) => jump(e.target.value, e.target.value)}>
          {picked === null && <option value="">{T("跳到文件", "Go to a file")}</option>}{diff.files.map((f) => <option key={f.path} value={f.path}>{f.path}</option>)}</Select>}{wide && diff && diff.files.length > 0 && <Segments label={T("怎么显示", "How to show them")} value={split} onPick={(v) => { localStorage.setItem("bswat-diff", v); setSplit(v); }} options={[{ value: "one", name: T("合并", "Unified") }, { value: "split", name: T("并排", "Side by side") }]} />}</div>
        {error && <p className="err">{error}</p>}{!diff && !error && <p className="h">{T("正在读取…", "Loading…")}</p>}
        {diff && !diff.files.length && <p className="h">{T("没有改动文件。", "No file was changed.")}</p>}
        {diff?.files.map((f) => { const source = canShow(f.path) ? sourceOf(f) : null; return <Change key={f.path} file={f} split={split === "split" && wide} theme={storedTheme()} onShow={source ? () => open(source) : undefined} />; })}
        {diff && diff.total_files > diff.files.length && <p className="h">{T(`一共 ${diff.total_files} 个文件，这里显示了前 ${diff.files.length} 个。`, `${diff.total_files} files in all; the first ${diff.files.length} are shown.`)}</p>}
      </div></div>
  </section>;
}

/** `lead`: the one place on screen whose button is orange. */
export function TaskReview({ taskId, desk, tick, lead, onGone, onDetails }: { taskId: string; desk: Desk; tick: number; lead: boolean; onGone: () => void; onDetails: () => void }) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [diff, setDiff] = useState<TaskDiff | null>(null);
  const [error, setError] = useState("");
  useEffect(() => { api<TaskDetail>(`/api/live/tasks/${q(taskId)}`).then(setDetail, (err: Error) => { if (err instanceof ApiError && err.status === 404) onGone(); else setError(err.message); }); }, [taskId, tick]);
  const last = detail?.attempts.find((a) => a.report);
  const stamp = detail && `${detail.task.status} ${detail.task.attempt_no} ${last?.attempt_no}`;
  useEffect(() => {
    if (!detail) return;
    if (!last) { setError(T("它还没有交回改动。", "It has not handed in any changes yet.")); return; }
    api<TaskDiff>(`/api/live/tasks/${q(taskId)}/diff?project_id=${q(desk.projectId)}`).then((d) => { setDiff(d); setError(""); }, (err: Error) => setError(err.message));
  }, [taskId, desk.projectId, stamp]);
  const { item: found, mine, early } = decisionFor(taskId, detail, desk);
  const item = found && { ...found, actions: found.actions.filter((a) => a.id !== "view_diff") };
  const task = detail?.task;
  const checks = last?.report?.verification_results ?? [];
  const passed = checks.length > 0 && checks.every((r) => r.passed || r.skipped);
  const agent = desk.entities.find((e) => (e.agent_id ?? e.id) === task?.target_agent);
  return <Sheet title={plainTitle(task?.title ?? T("任务", "Task"))} diff={diff} error={error}
    sub={task && <><AgentMark small entity={agent} worker={desk.ws.snap.workers.find((w) => w.agent_id === task.target_agent)} /><span>{agentName(desk, task.target_agent)}</span><span>{passed ? T("检查已通过", "checks passed") : standOf(task)}</span></>}
    acts={<div className="decide"><button type="button" className="ghost" onClick={onDetails}>{T("细节", "Details")}</button>{item && <ItemActions item={item} desk={desk} primary={mine && lead} />}</div>}
    note={<>{item && <p className="why">{mine && <State is="you" size={14} />}<span>{early && T("在等规划者审查，你也可以现在就决定。", "It waits for the orchestrator's review; you can also decide now. ")}{itemDetail(item, desk)}</span></p>}
      {last?.report?.summary && <div className="did"><Prose text={last.report.summary} /></div>}</>}
    sourceOf={(f) => ({ projectId: desk.projectId, taskId, attemptNo: last?.attempt_no, path: f.path, oldPath: f.old_path, status: f.status })} />;
}

/** The place of a task's id in `Desk.reviewing` while a whole batch is looked at. */
export const BATCH = "*";
/** The tab a delivery is looked at in: whether it is open decides whether there is anything to send. */
export interface DeliverTab { open: boolean; show: () => void; close: () => void }
/** What `useDelivery` gives for the batch that waits: what the click does, and the click. */
/** `bare`: what is said beside the button when nothing tested the result, and the way to enter a check command. */
export interface Handover { title: string; act: string; sentence: string; going: string | null; go: () => void; commit: string | null; bare?: { text: string; fill?: () => void } }
export function BatchReview({ hand, desk, lead }: { hand: Handover; desk: Desk; lead: boolean }) {
  const [diff, setDiff] = useState<TaskDiff | null>(null);
  const [error, setError] = useState("");
  const sending = hand.going !== null; // what is being sent stays in view: once it has arrived, nothing is left to list
  useEffect(() => {
    if (sending) return;
    let here = true;
    api<TaskDiff>(`/api/live/projects/${q(desk.projectId)}/integration/diff`).then((d) => { if (here) { setDiff(d); setError(""); } }, (err: Error) => { if (here) setError(err.message); });
    return () => { here = false; };
  }, [desk.projectId, hand.commit, sending]);
  const n = diff?.tasks?.length ?? 0;
  return <Sheet title={hand.title} diff={diff} error={error}
    sub={diff && <span>{[n > 0 && T(`${n} 个任务`, `${n} ${n === 1 ? "task" : "tasks"}`), T(`${diff.total_files} 个文件`, `${diff.total_files} ${diff.total_files === 1 ? "file" : "files"}`)].filter(Boolean).join(T("，", ", "))}</span>}
    acts={<div className="decide"><button type="button" className={lead ? "you" : ""} disabled={hand.going !== null} onClick={hand.go}>{hand.going ?? hand.act}</button></div>}
    note={<><p>{hand.sentence}</p>{hand.bare && <p className="why"><Icon name="warn" /><span>{hand.bare.text}{hand.bare.fill && <> <button type="button" className="link" onClick={hand.bare.fill}>{T("填验收命令", "Enter a check command")}</button></>}</span></p>}</>} undo={hand.going ? undefined : (id, title) => { const task = desk.ws.snap.snapshot?.runs.flatMap((r) => r.tasks).find((t) => t.task_id === id); const word = task && undoWord(task);
      return word ? <button type="button" className="link" onClick={() => desk.openTask(id)}>{word}</button> : task && canUndo(task) && <UndoButton taskId={id} title={title} desk={desk} />; }} sourceOf={(f) => ({ projectId: desk.projectId, ref: "integration", path: f.path })} />;
}
