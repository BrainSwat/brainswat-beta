import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { AgentMark } from "./Agent";
import { ItemActions, agentName, itemDetail, type Desk, Reviewing } from "./Actions";
import { api, q } from "./api";
import { arrived, keyFor, taskPlace } from "./drafts";
import { draftSent, moveDraft, sending, setDraft, useDraft, useSending } from "./useDraft";
import { anotherOpen, asked, nextStep, noteState, timeline, type Entry } from "./taskTalk";
import { Gallery, Said } from "./Files";
import { pictured } from "./markdown";
import { PHONE } from "./frame";
import { T, clock, lang } from "./i18n";
import { OPEN_RUN, RUNNING, activity, headline } from "./model";
import { standOf } from "./TaskDialog";
import { raiseItem } from "./TaskExtras";
import { Agreement, LevelChoice, LevelTag, SendButton, agreeFirst, usePermission } from "./Permission";
import { LEVELS, levelOf, sending as sendingWith } from "./permissionText";
import type { Conversation, InboxItem, Level, Run, Task, TaskDetail } from "./types";
import { Icon, Prose, useAct, useSay } from "./ui";
import { UndoPart } from "./Undo";
import { isUndone } from "./flow";

const AWAY = {
  offline: ["规划者离线了，你可以直接决定。", "The orchestrator is offline, so you can decide."],
  stopped: ["规划者停下来了，你可以直接决定。", "The orchestrator has stopped, so you can decide."],
  quota: ["规划者额度用完了，你可以直接决定。", "The orchestrator is out of quota, so you can decide."],
} as const;

/** Why this item came to the operator, before its usual description. */
export const whyMe = (item: InboxItem): string => (item.planner_away ? T(...(AWAY[item.planner_away] as [string, string])) : "");

/** A review with its second answer: sending the work back with what should change. */
export function withSendBack(item: InboxItem, projectId: string): InboxItem {
  if (item.kind !== "review" || !item.task_id || item.actions.some((a) => a.id === "redo")) return item;
  return { ...item, actions: [...item.actions, {
    id: "redo", method: "POST", path: `/api/live/tasks/${q(item.task_id)}/reject`, body: { project_id: projectId }, input: "review_feedback",
  }] };
}

/** What the operator can decide about a task now: what waits for them (`mine`), or what the planner would settle and they may too. */
export function decisionFor(taskId: string, detail: TaskDetail | null | undefined, desk: Desk): { item?: InboxItem; mine: boolean; early: boolean } {
  const task = detail?.task;
  const outside = detail?.attempts.find((a) => a.attempt_no === task?.attempt_no)?.scope_outside ?? []; // approving allows these too, so it is said
  const found = desk.ws.inbox.find((i) => i.task_id === taskId || (task?.status === "AWAITING_APPROVAL" && i.kind === "awaiting_approval" && i.task_ids?.includes(taskId)));
  const early: InboxItem | undefined = !found && task?.status === "IN_REVIEW" ? { kind: "review", run_id: null, task_id: taskId, task_title: task.title, agent_id: task.target_agent,
    actions: [{ id: "accept", method: "POST", path: `/api/live/tasks/${q(taskId)}/accept`, body: { project_id: desk.projectId, attempt_no: task.attempt_no } }], ...(outside.length ? { scope_outside: { count: outside.length, files: outside } } : {}) } : undefined;
  const item = found ?? early ?? (task?.status === "NEEDS_DECISION" ? raiseItem(task, desk.projectId) : undefined);
  return { item: item && withSendBack({ ...item, actions: item.actions.filter((a) => a.id !== "open_task" && a.id !== "open_run") }, desk.projectId), mine: Boolean(found), early: Boolean(early) };
}

const mark = (desk: Desk, id: string) => <AgentMark small entity={desk.entities.find((e) => (e.agent_id ?? e.id) === id)} worker={desk.ws.snap.workers.find((w) => w.agent_id === id)} />;

export const childrenOf = (runs: Run[], view: Conversation): Task[] => [...runs].filter((r) => view.run_ids.includes(r.run_id))
  .sort((a, b) => a.started_at.localeCompare(b.started_at)).flatMap((r) => r.tasks);

function Row({ entry, desk, detail, planner, live }: { entry: Entry; desk: Desk; detail: TaskDetail; planner: string; live: boolean }) {
  if (entry.kind === "said") {
    const more = entry.cut && "…";
    if (entry.mine) return <div className="m me">{entry.back && <small>{T("打回重做", "Sent back")}</small>}{entry.text}{more}</div>;
    const text = <Prose text={entry.text + (more || "")} />;
    return <div className="m it"><div className="who"><b>{planner}</b><span className="h">{entry.back ? T("打回重做", "sent it back") : T("交代", "asked for")}</span><time>{clock(entry.at)}</time></div>
      {entry.first && entry.text.length > 400 ? <details className="steps"><summary>{T("看完整要求", "The whole request")}</summary>{text}</details> : text}</div>;
  }
  if (entry.kind === "steps") {
    const line = (s: (typeof entry.steps)[number]) => <div key={s.id} className={`note ${s.tone || "run"}`} aria-live="off"><Icon name={s.tone === "ok" ? "check" : s.tone === "wait" ? "warn" : "play"} /><span>{s.text}</span><time>{clock(s.at)}</time></div>;
    if (live || entry.steps.length === 1) return <>{entry.steps.map(line)}</>;
    return <><details className="steps m"><summary>{T(`过程，${entry.steps.length} 步`, `Worked through ${entry.steps.length} steps`)}</summary><ol>{entry.steps.map((s) => <li key={s.id}>{s.text}</li>)}</ol></details>
      {entry.steps.filter((s) => s.tone).map(line)}</>;
  }
  const { attempt } = entry;
  const { report } = attempt;
  const source = { projectId: desk.projectId, taskId: detail.task.task_id, attemptNo: attempt.attempt_no };
  return <div className="m it"><div className="who">{mark(desk, attempt.agent_id)}<b>{agentName(desk, attempt.agent_id)}</b>{detail.attempts.length > 1 && <span className="h">{T(`第 ${attempt.attempt_no} 次`, `attempt ${attempt.attempt_no}`)}</span>}<time>{clock(entry.at)}</time></div>
    {report!.summary && <Said text={report!.summary} source={source} />}
    {report!.status === "SUCCESS" && <Gallery files={(report!.git?.changed_files ?? []).filter((f) => f.change_type !== "D" && !pictured(report!.summary ?? "").includes(f.path)).map((f) => ({ ...source, path: f.path, status: f.change_type }))} />}
    {report!.blockers?.map((b) => <p key={b}>{b}</p>)}
    {report!.needs_permission?.reason && !detail.task.permission?.needs && <p>{report!.needs_permission.reason}</p>}
    {report!.details && <details className="steps"><summary>{T("完整报告", "Full report")}</summary><Said text={report!.details} source={source} /></details>}
    {report!.verification_results?.map((r) => <details key={r.name} className="check"><summary><span className={`st ${r.skipped ? "" : r.passed ? "ok" : "wait"}`}><i /><span><code>{r.cmd || r.name}</code> {r.skipped ? T("没有运行", "not run") : r.passed ? T("通过", "passed") : T("没通过", "failed")}</span></span></summary>
      <pre>{r.output_tail || T("没有输出", "No output")}</pre></details>)}
  </div>;
}

/** One task of a conversation as a conversation of its own: what was asked, done, checked and decided, and going on with it. */
export function Child({ taskId, desk, tick, view, planner, open }: {
  taskId: string; desk: Desk; tick: number; view: Conversation; planner: string; open: (taskId: string) => void;
}) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [error, setError] = useState("");
  const place = taskPlace(desk.projectId, taskId);
  const draft = useDraft(place);
  const onTheWay = useSending(place);
  const { busy, act } = useAct();
  const say = useSay();
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const stuck = useRef(true);
  const [again, setAgain] = useState(0);
  const shown = useRef(true); // still on screen when an answer comes
  useEffect(() => { shown.current = true; return () => { shown.current = false; }; }, []);
  const url = `/api/live/tasks/${q(taskId)}`;
  useEffect(() => {
    let here = true;
    api<TaskDetail>(url).then((d) => { if (here) { setDetail(d); setError(""); } }, (err: Error) => { if (here) setError(err.message); });
    return () => { here = false; };
  }, [url, tick, again]);
  useEffect(() => { if (stuck.current && log.current) log.current.scrollTop = log.current.scrollHeight; }, [detail, lang]);
  useLayoutEffect(() => { const el = input.current; if (el) { el.style.height = "auto"; el.style.height = `${Math.min(el.scrollHeight, window.innerHeight / 3)}px`; } }, [draft, lang]);

  const task = detail?.task;
  const runs = desk.ws.snap.snapshot?.runs ?? [];
  const busyElsewhere = Boolean(task && anotherOpen(runs, view.run_ids, task.run_id, OPEN_RUN));
  const next = task ? nextStep(task.status, { run: busyElsewhere, closed: view.read_only || Boolean(view.archived_at), undone: isUndone(task) }) : null;
  const who = agentName(desk, task?.target_agent);
  const { item, mine: found, early } = decisionFor(taskId, detail, desk);
  const entries = detail ? timeline(detail, (id) => agentName(desk, id) || T("执行者", "an agent"), { id: view.brain_id, name: planner }) : [];
  const untested = Boolean(task && item?.kind === "review" && !task.spec.verification?.commands?.length); // the inbox may know the item before the task is read
  // A message that starts the agent again gives it a permission; a task that only looks keeps to that.
  const [level, setLevel] = useState<Level | null>(null);
  const starts = next?.how === "continue" || next?.how === "retry";
  const permission = usePermission(starts && !PHONE ? task!.target_agent : null, desk);
  const auto = task ? levelOf(task, permission) : "edit_net";
  const chooses = starts && !PHONE && auto !== "read";
  const plan = sendingWith(permission, who, chooses ? level : null, auto);
  const live = Boolean(task && RUNNING.includes(task.status));
  const from = task ? asked(task.spec.objective.summary).from : null;
  // An answer that changes this task shows at once, not with the next event.
  const here: Desk = { ...desk, refresh: async () => { await desk.refresh(); setAgain((n) => n + 1); } };

  const asks = starts && plan.agrees;
  const send = (agreed = false) => {
    const text = draft.trim();
    if (!text || onTheWay || !next?.how || (starts && plan.blocked)) return;
    if (asks && !agreed) { say(agreeFirst()); return; }
    void act(() => sending(place, async () => {
      const project = { project_id: desk.projectId };
      stuck.current = true;
      if (next.how === "note") {
        const what = `${place} ${text}`;
        try { await api(`${url}/notes`, "POST", { ...project, note_id: keyFor(what), text }); } catch (err) { void here.refresh(); throw err; }
        arrived(what);
      } else if (next.how === "add") await api(`${url}/retry`, "POST", { ...project, spec_patch: { objective_append: text } });
      else if (next.how === "retry") await api(`${url}/retry`, "POST", { ...project, feedback: text, ...plan.body });
      else {
        const made = await api<{ task_id: string }>(`${url}/continue`, "POST", { ...project, message: text, ...plan.body });
        if (made.task_id !== taskId) {
          draftSent(place, text);
          moveDraft(place, taskPlace(desk.projectId, made.task_id)); // what was typed behind it meanwhile
          say(T("新任务已开始排队，接着上一个做", "A new task is queued; it goes on from the last one"));
          await desk.refresh();
          if (shown.current) open(made.task_id);
          return;
        }
      }
      draftSent(place, text); setLevel(null);
      await here.refresh();
    }));
  };

  const takeBack = (id: string) => void act(async () => {
    try {
      const { text } = await api<{ text: string }>(`${url}/notes/${q(id)}?project_id=${q(desk.projectId)}`, "DELETE");
      setDraft(place, (now) => [text, now.trim()].filter(Boolean).join("\n\n"));
      input.current?.focus();
    } finally { await here.refresh(); }
  });

  return <>
    <div id="log" ref={log} aria-live="polite" onScroll={(e) => { const el = e.currentTarget; stuck.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60; }}>
      {error && <p className="err">{error}</p>}
      {!detail && !error && <p className="h">{T("正在读取…", "Loading…")}</p>}
      {detail && task && <>
        <div className="kidhead">{mark(desk, task.target_agent)}<b>{who}</b><span>{standOf(task)}</span>{task.permission && <LevelTag level={live && task.permission.ran && !task.permission.ran.not_applied ? task.permission.ran.level : task.permission.level} />}
          <span className="links">{Boolean(detail.attempts.some((a) => a.report)) && <button className="link" onClick={() => desk.seeChanges(taskId)}>{T("看改动", "See changes")}</button>}<button className="link" onClick={() => desk.openTask(taskId)}>{T("细节", "Details")}</button></span></div>
        {from && <p className="h">{T("接着这个任务做的：", "Goes on from: ")}<button className="link" onClick={() => open(from)}>{runs.flatMap((r) => r.tasks).find((t) => t.task_id === from)?.title.replace(/^\[续\] /, "") ?? from}</button></p>}
        {entries.map((entry, i) => <Row key={entry.id} entry={entry} desk={desk} detail={detail} planner={planner} live={live && i === entries.length - 1} />)}
        {live && <p className="busy m" aria-live="off">{(task.progress?.last_action && activity(task.progress.last_action)) || T(`${who} 正在做…`, `${who} is working…`)}</p>}
        <UndoPart key={taskId} task={task} desk={here} tick={detail} told />
        {item && <div className={found ? "m ask" : "m done"}><b>{found || !early ? headline(item) : T("等规划者审查", "Waiting for the orchestrator's review")}</b>
          <p>{[!found && (early ? T("你也可以现在就决定。", "You can also decide now.") : T("规划者会决定，你也可以现在就决定。\n", "The orchestrator decides about it; you can also decide now.\n")), whyMe(item), untested ? T(`${who} 做完了，没有验收命令检查过它。`, `${who} finished it; no check has tested it.`) : itemDetail(item, desk)].filter(Boolean).join(T("", " "))}</p>
          {desk.reviewing.has(taskId) ? <Reviewing /> : <ItemActions item={item} desk={here} primary={found && !desk.reviewing.size} />}</div>}
        {task.notes?.map((note) => { const { held, text } = noteState(task.status); return <div key={note.note_id} className={`m me later ${held ? "held" : ""}`}>{note.text}
          <small>{text} · <button className="link" disabled={busy} onClick={() => takeBack(note.note_id)}>{held ? T("放回输入框", "Put it back in the box") : T("撤回", "Take back")}</button></small></div>; })}
      </>}
    </div>
    <div id="comp">{starts && (draft.trim() || plan.blocked) && <Agreement plan={plan} />}<div id="box">
      <textarea ref={input} rows={1} value={draft} disabled={!next?.how} onChange={(e) => setDraft(place, e.target.value)} aria-label={T(`对 ${who} 说`, `Message ${who}`)} placeholder={next?.hint ?? ""}
        onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); } }} />
      <div className="row"><span className="to">{T(`发给 ${who}`, `To ${who}`)}</span>{chooses && <LevelChoice chip value={level} auto={auto} levels={LEVELS.slice(1)} permission={permission} onPick={setLevel} />}<span className="gap" />
        <SendButton agrees={asks} disabled={busy || onTheWay || !next?.how || !draft.trim() || (starts && plan.blocked)} onSend={() => send(asks)} title={next?.hint} /></div>
    </div></div>
  </>;
}
