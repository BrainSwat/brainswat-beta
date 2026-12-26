// The tasks of a batch in the conversation, as a tree that grows with the work: what was planned, who does what right now, what
// went wrong before and what is merged. Every movement comes from something that happened: a task that appeared, a change between
// two readings (the same ones the canvas draws), a step an agent reported.
import { useLayoutEffect, useRef, useState } from "react";
import { AgentMark } from "./Agent";
import { agentName, markOf, type Desk } from "./Actions";
import { Again, brainOf, detail } from "./Cards";
import { RUNNING, inStep, isReviewed, tokens, type Change } from "./flow";
import { T, clock } from "./i18n";
import { Mark, Since } from "./Marks";
import { activity, shortCount } from "./model";
import { levelName } from "./permissionText";
import { unseenSince } from "./sight";
import { EVENT_LOOK, standIcon, stateWords } from "./stages";
import { State, type Stand } from "./State";
import { lastSteps, useLight, useSteps } from "./steps";
import { plainTitle } from "./taskTalk";
import { resultOf, took } from "./TaskWork";
import { byChecks, count, fold, isOpen, kept, rowOf, type Past, type Row, type Tree } from "./taskTree";
import type { Task } from "./types";
import { Icon } from "./ui";
import { UndoButton } from "./Undo";
import { canUndo, undoRuns, undoWord } from "./undoText";

/** Where the trees of a conversation are folded or opened by hand; it outlives a look into one of the tasks. */
export interface Folds { is: Record<string, boolean>; set: (key: string, on: boolean) => void }

const FRESH_MS = 1200;
/** Which of these appeared since the last reading. What is there when the conversation is opened, or after a gap, is not new. */
export function useFresh(scope: string | null, ids: string[] | null, tick: number): Set<string> {
  const last = useRef<{ scope: string | null; at: number; ids: Set<string> } | null>(null);
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const key = ids?.join(" ");
  useLayoutEffect(() => {
    if (!ids) return;
    const was = last.current;
    const at = Date.now();
    last.current = { scope, at, ids: new Set(ids) };
    const found = was?.scope === scope && inStep(was.at, at) && !unseenSince(was.at) ? ids.filter((id) => !was.ids.has(id)) : [];
    if (found.length) setFresh(new Set(found));
    else if (was?.scope !== scope) setFresh(new Set());
  }, [scope, key, tick]);
  useLayoutEffect(() => {
    if (!fresh.size) return;
    const timer = setTimeout(() => setFresh(new Set()), FRESH_MS);
    return () => clearTimeout(timer);
  }, [fresh]);
  return fresh;
}

const WIRE = "M10 0V5.500Q10 13 17.500 13H23"; // from the trunk to the mark of the row
/** The line of one task: calm in the colour of its state, drawn over once by what just happened, a light for a reported step. */
function Wire({ id, trunk, change, lit }: { id: string; trunk: boolean; change?: Change; lit: boolean }) {
  const el = useRef<SVGSVGElement>(null);
  const n = useLight(lit, (step) => step.task === id);
  const up = trunk ? el.current?.closest("li")?.offsetTop ?? 0 : 0; // the light runs to the first row, past the ones above
  const look = change && EVENT_LOOK[change.kind];
  return <svg ref={el} className="wire" viewBox="0 0 40 24" aria-hidden="true">
    <path d={WIRE} />
    {look?.line && <path key={change!.key} className={`drawn m-${look.mood} ${look.back || look.line === "project" ? "back" : ""} ${look.half ? "half" : ""}`} pathLength={1} d={WIRE} />}
    {n > 0 && <path key={`light ${n}`} className="light" d={`M10 ${-up}V5.500Q10 13 17.500 13H23`}
      style={{ strokeDasharray: `14 ${up + 80}`, "--from": -(up + 30), animationDuration: `${Math.min(900, 420 + up * 1.4)}ms` } as React.CSSProperties} />}
  </svg>;
}

/** The shape of the state, small beside its word; a new one fades in, the one it was opened with is simply there. */
function Now({ is, at }: { is: Stand; at: number }) {
  const first = useRef<Stand | null>(is);
  if (first.current !== is) first.current = null;
  return <span className={`now ${first.current === null ? "turned" : ""}`}><State key={is} is={is} at={at} size={14} /></span>;
}

/** What the agent does at the moment, the newest step in the place of the one before. */
function Live({ task }: { task: Task }) {
  const n = useSteps(task.task_id);
  const said = lastSteps(task.task_id, task.attempt_no).at(-1)?.text ?? task.progress?.last_action;
  const text = said ? activity(said) : T("刚开始，还没有输出", "Just started, no output yet");
  return <span key={n} className={`step ${n ? "swap" : ""}`} title={text}>{text}</span>;
}

/** What happened to a task before, in a few words. */
function pastText(p: Past): string {
  const nth = p.no ? T(`第 ${p.no} 次`, `Attempt ${p.no} `) : "";
  if (p.kind === "granted") return p.level ? T(`你允许了「${levelName(p.level)}」`, `You allowed “${levelName(p.level)}”`) : T("你允许了它要的权限", "You allowed what it asked for");
  if (p.kind === "back") return T(`打回重做${p.text ? `：${p.text}` : ""}`, `Sent back${p.text ? `: ${p.text}` : ""}`);
  if (!byChecks(p)) return p.status ? T(`${nth}${nth && "："}${resultOf(p.status)}`, `${nth}${resultOf(p.status)}`) : T(`${nth}没做成`, `${nth || "It "}failed`);
  const which = p.checks?.length ? p.checks.join(T("、", ", ")) : "";
  return T(`${nth}没通过检查${which && `：${which}`}`, `${nth || "It "}failed its checks${which && `: ${which}`}`);
}
const PAST_GLYPH = { failed: "bad", back: "back", granted: "ok" } as const;

function TaskRow({ row, desk, all, trunk, fresh, change, lit, kin, onKin, open, onOpen }: {
  row: Row; desk: Desk; all: Task[]; trunk: boolean; fresh: boolean; change?: Change; lit: boolean; kin: boolean; onKin: (ids: string[]) => void; open: boolean; onOpen: (on: boolean) => void;
}) {
  const { task, now } = row;
  const { ws, projectId } = desk;
  const may = desk.unsent || isOpen(ws.snap.snapshot?.runs.find((r) => r.run_id === task?.run_id));
  const who = agentName(desk, row.agent);
  const title = plainTitle(row.title);
  const waits = ["deps", "quota", "balance", "busy"].includes(now?.is ?? ""); // what for is said in full
  const word = !now ? "" : task && undoWord(task) ? undoWord(task)! : task && waits ? detail(task, now, all, desk)
    : stateWords(now, { checked: task?.progress?.verification, reviewed: Boolean(task && isReviewed(task, brainOf(desk, ws.snap.snapshot?.runs ?? [], task), projectId)) });
  const what = !task || !now || waits ? "" : now.is === "permission" && task.permission?.waiting ? T(`要「${levelName(task.permission.waiting.level)}」`, `wants “${levelName(task.permission.waiting.level)}”`)
    : ["review", "merged", "kept"].includes(now.is) ? row.result?.split("\n")[0]!.replaceAll(/[*`#]/g, "").trim() || "" : detail(task, now, all, desk);
  const before = kept(row);
  useSteps(row.id); // the first steps bring the arrow
  const steps = task && RUNNING.includes(task.status) ? lastSteps(row.id, task.attempt_no) : [];
  const long = row.result && row.result.length > 60 ? row.result.replaceAll(/[*`#]/g, "") : ""; // more than its line shows
  const more = row.past.length > 0 || steps.length > 1 || Boolean(long);
  return <li className={`br m-${now?.mood ?? "rest"} ${now?.is === "deps" ? "deps" : ""} ${kin ? "kin" : ""} ${fresh ? "fresh" : ""}`} data-row={row.id}
    onMouseEnter={() => onKin(task?.depends_on ?? [])} onMouseLeave={() => onKin([])}>
    {trunk && <Wire id={row.id} trunk={trunk} change={change} lit={lit} />}
    <span className="node"><AgentMark tile {...markOf(desk, row.agent)} /></span>
    <div className="hd"><button className="ti" title={T("打开这个任务的对话", "Open this task's conversation")} aria-label={`${title}${T("，", ", ")}${[who, word].filter(Boolean).join(T("，", ", "))}`} onClick={() => desk.openTask(row.id)}>{title}</button>
      {task && <Again task={task} />}
      {now?.is === "merged" && task && canUndo(task) && may && <UndoButton taskId={row.id} title={title} desk={desk} />}
      {task && now && now.step >= 0 && now.mood !== "ok" && ["run", "hold"].includes(now.mood) ? <Since at={task.progress?.started_at} label={T("这一次", "This attempt")} />
        : now && ["ok", "bad"].includes(now.mood) && row.at && <time>{clock(task?.updated_at ?? row.at)}</time>}
      {more && <button className="more" aria-expanded={open} aria-label={open ? T("收起经过", "Hide what happened") : T("看经过", "Show what happened")} onClick={() => onOpen(!open)}><Icon name="down" /></button>}</div>
    {before && !open && <p className={`was ${before.kind}`} title={pastText(before)}><Mark glyph={PAST_GLYPH[before.kind]} /><span>{pastText(before)}</span></p>}
    <p className="is"><Now is={undoRuns(task?.undo) ? "run" : now ? standIcon(now) : "gone"} at={now?.step ?? 0} />
      <span className="by">{who}</span>{word && <span className="word" title={waits ? word : undefined}>{word}</span>}
      {task && now && (now.is === "work" || now.is === "quiet") ? <Live task={task} /> : what && <span className="step" title={what}>{what}</span>}</p>
    {open && more && <div className="in">
      {row.past.map((p) => <p key={`${p.kind} ${p.at}`} className={p.kind}><Mark glyph={PAST_GLYPH[p.kind]} /><span>{pastText(p)}</span><time>{clock(p.at)}</time></p>)}
      {steps.length > 1 && steps.map((s) => <p key={s.at + s.text}><span>{activity(s.text)}</span></p>)}
      {long && <p><span>{long}</span></p>}</div>}
  </li>;
}

/** Several tasks that need no look, as one row that opens. */
function Several({ mood, text, open, onOpen }: { mood: "ok" | "rest"; text: string; open: boolean; onOpen: (on: boolean) => void }) {
  return <li className={`br many m-${mood}`}><svg className="wire" viewBox="0 0 40 24" aria-hidden="true"><path d={WIRE} /></svg><span className="node"><State is={mood === "ok" ? "ok" : "wait"} /></span>
    <div className="hd"><button className="ti" aria-expanded={open} onClick={() => onOpen(!open)}>{text}<Icon name="down" /></button></div></li>;
}

export function TaskTree({ tree, desk, fresh, drawn, ended, lit, older, folds, onAsk, onTop }: {
  tree: Tree; desk: Desk; fresh: Set<string>; drawn: Change[]; ended: Change[]; lit: boolean;
  older: boolean; folds: Folds; onAsk: () => void; onTop: (el: HTMLElement) => void;
}) {
  const list = useRef<HTMLUListElement>(null);
  const [kin, setKin] = useState<string[]>([]);
  const { inbox, snap } = desk.ws;
  const runs = snap.snapshot?.runs ?? [];
  const run = runs.find((r) => r.run_id === tree.runId);
  const tasks = new Map(runs.flatMap((r) => r.tasks).map((t) => [t.task_id, t]));
  const rows = tree.branches.map((one) => rowOf(one, tasks, inbox));
  const all = run?.tasks ?? [];
  const change = (id: string) => drawn.filter((c) => c.task?.task_id === id).at(-1);
  const line = (row: Row) => <TaskRow key={row.id} row={row} desk={desk} all={all} trunk={tree.planned} fresh={fresh.has(row.id)} change={change(row.id)} lit={lit}
    kin={kin.includes(row.id)} onKin={setKin} open={folds.is[row.id] ?? false} onOpen={(on) => folds.set(row.id, on)} />;
  if (!tree.planned) return <section className="tree one" aria-label={T("交给它的任务", "The task you gave")} aria-live="off"><ul>{rows.map(line)}</ul></section>;

  const n = count(tree, rows, inbox);
  const open = isOpen(run);
  const time = run?.finished_at ? took(run.started_at, run.finished_at) : "";
  const merged = (word: "short" | "full"): string => n.merges ? word === "short" ? T(`合入 ${n.done}`, `${n.done} merged`) : T(`${n.done} 个合入`, `${n.done} merged`) : T(`做完 ${n.done}`, `${n.done} done`);
  const name = run?.title ?? T(`${rows.length} 个任务`, `${rows.length} ${rows.length === 1 ? "task" : "tasks"}`);
  if (older && !folds.is[tree.key]) return <button className="olds" aria-expanded={false} onClick={() => folds.set(tree.key, true)} title={T("展开这一批", "Show this batch")}>
    <State is={run && run.status !== "COMPLETED" ? "gone" : "ok"} />
    <span>{name}</span><time>{[merged("full"), time].filter(Boolean).join(" · ")}</time><Icon name="down" /></button>;

  const groups = fold(rows, new Set([...fresh, ...ended.flatMap((c) => c.task?.task_id ?? [])]));
  const showDone = folds.is[`done ${tree.key}`] ?? false;
  const showLater = folds.is[`later ${tree.key}`] ?? false;
  const waits = rows.length > 0 && rows.every((row) => row.now?.is === "approval");
  const say = waits ? T(`打算分成 ${n.total} 个任务，等你同意`, `A plan of ${n.total} ${n.total === 1 ? "task" : "tasks"}, waiting for your go-ahead`)
    : run?.status === "VERIFYING" ? T("正在做收尾检查", "Running the closing check") : run?.status.startsWith("PAUSED") ? T("这一批暂停了", "This batch is paused")
      : T(`${n.total} 个任务`, `${n.total} ${n.total === 1 ? "task" : "tasks"}`);
  const spent = tokens(run?.usage) + tokens(run?.brain_usage);
  const sum = [open && !waits && run ? <>{T("用时 ", "")}<Since at={run.started_at} label={T("这一批", "This batch")} /></> : time && T(`用时 ${time}`, time),
    spent > 0 && (open ? T(`已用 ${shortCount(spent)} token`, `${shortCount(spent)} tokens so far`) : `${shortCount(spent)} token`),
    n.again > 0 && T(`重做 ${n.again} 次`, `${n.again} ${n.again === 1 ? "redo" : "redos"}`)].filter(Boolean);
  return <section className={`tree ${open ? "" : "over"}`} aria-label={T("这一批任务", "The tasks of this batch")} aria-live="off">
    <div className="root">
      <button className="say" title={T("回到这一批的开头", "Back to the start of this batch")} onClick={() => list.current && onTop(list.current)}>{say}{!waits && <small>{[n.done > 0 && merged("short"), n.working > 0 && T(`${n.working} 个在做`, `${n.working} working`)].filter(Boolean).join(T("，", ", "))}</small>}</button>
      
      {open && n.asks.length > 0 && <button type="button" className="ghost s asked" onClick={onAsk}><State is="you" size={14} />{T(`${n.asks.length} 件等你`, `${n.asks.length} for you`)}</button>}
      {older ? <button className="more" aria-expanded onClick={() => folds.set(tree.key, false)} aria-label={T("收起这一批", "Hide this batch")}><Icon name="down" /></button> : !open && <time>{clock(tree.at)}</time>}</div>
    <ul ref={list}>
      {groups.done.length > 0 && <Several mood="ok" open={showDone} onOpen={(on) => folds.set(`done ${tree.key}`, on)} text={n.merges ? T(`已合入 ${groups.done.length} 个`, `${groups.done.length} merged`) : T(`做完 ${groups.done.length} 个`, `${groups.done.length} done`)} />}
      {showDone && groups.done.map(line)}
      {groups.shown.map(line)}
      {groups.later.length > 0 && <Several mood="rest" open={showLater} onOpen={(on) => folds.set(`later ${tree.key}`, on)} text={T(`还有 ${groups.later.length} 个没开始`, `${groups.later.length} not started`)} />}
      {showLater && groups.later.map(line)}
    </ul>
    {sum.length > 0 && <p className="sum">{sum.map((x, i) => <span key={i}>{x}</span>)}</p>}
  </section>;
}
