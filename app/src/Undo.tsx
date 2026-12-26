// Undoing an accepted task whose work has not been delivered: the button, and what became of it.
import { useCallback, useEffect, useState } from "react";
import { agentName, type Desk } from "./Actions";
import { api, q } from "./api";
import { Select, sure } from "./controls";
import { isUndone } from "./flow";
import { PHONE } from "./frame";
import { T, lang } from "./i18n";
import type { Undo, UndoPlan } from "./types";
import { Icon, useAct, useSay } from "./ui";
import { buildsOnIt, undoFailed, undoIsGiven, undoRuns, undoSays } from "./undoText";

const urlOf = (taskId: string) => `/api/live/tasks/${q(taskId)}/undo`;

/** Undoes a task, or puts it back. It can be put back, so it is asked about only when other tasks build on it. */
export function useUndo(desk: Desk) {
  const { busy, act } = useAct();
  const say = useSay();
  const undo = (taskId: string, how: { restore?: boolean; unchecked?: boolean } = {}, failed?: () => void) => act(async () => {
    if (!how.restore) {
      const plan = await api<UndoPlan>(urlOf(taskId));
      if (!plan.available) throw new Error(plan.reason ?? "");
      if (plan.dependents.length && !(await sure({ title: T("撤销这个任务？", "Undo this task?"), text: buildsOnIt(plan), act: T("撤销", "Undo") }))) return;
    }
    const now = await api<Undo>(urlOf(taskId), "POST", how);
    if (undoFailed(now)) failed?.();
    else say(undoRuns(now) ? undoSays(now) : how.restore ? T("已放回来", "Put back") : T("已撤销，在任务里可以放回来", "Undone. You can put it back in the task"));
    await desk.refresh();
  });
  return { busy, undo };
}

/** On the line of a finished task. What stands in the way is told in the task. */
export function UndoButton({ taskId, title, desk }: { taskId: string; title: string; desk: Desk }) {
  const { busy, undo } = useUndo(desk);
  return <button type="button" className="ghost undo" disabled={busy} title={T("撤销：把它的改动从项目里去掉", "Undo: take its change out of the project")} aria-label={T(`撤销「${title}」`, `Undo “${title}”`)}
    onClick={() => void undo(taskId, {}, () => desk.openTask(taskId))}><Icon name="back" size={14} /></button>;
}

/** In the task itself: how the undo stands, what can be done about it, or why it cannot be undone. `told`: only what there is to tell. */
export function UndoPart({ task, desk, tick, told }: { task: { task_id: string; status: string; merge_commit?: string | null; undo?: Undo }; desk: Desk; tick: unknown; told?: boolean }) {
  const about = Boolean(task.undo) || (!told && task.status === "ACCEPTED" && Boolean(task.merge_commit));
  const [plan, setPlan] = useState<(UndoPlan & { agents: string[] }) | null>(null);
  const [agent, setAgent] = useState("");
  const { busy, undo } = useUndo(desk);
  const { busy: giving, act } = useAct();
  const read = useCallback(async () => { if (about) setPlan(await api<UndoPlan & { agents: string[] }>(urlOf(task.task_id)).catch(() => null)); }, [about, task.task_id, lang]);
  useEffect(() => { void read(); }, [read, tick, task.status, task.undo?.status]);
  if (!about || !plan) return null;
  const { last } = plan;
  const back = plan.action === "RESTORE";
  const wait = busy || giving;
  const then = (how?: { restore?: boolean; unchecked?: boolean }) => void undo(task.task_id, how).then(read);
  if (last && undoRuns(last)) return <p className="h undoes">{undoSays(last)}</p>;
  if (last && undoIsGiven(last)) return <p className="h undoes">{T("Agent 正在把它的改动去掉：", "An agent is taking its change out: ")}<button type="button" className="link" onClick={() => desk.openTask(last.helper!.task_id)}>{T("看任务", "open the task")}</button></p>;
  const failed = last && undoFailed(last) ? last : null;
  const hands = failed?.action === "UNDO" && failed.status !== "ERROR" && plan.available;
  const chosen = agent || plan.agents[0] || "";
  return <div className="undoes">
    {last && <p className={failed ? "" : "h"}>{undoSays(last)}</p>}
    {failed?.failed_checks.map((check) => check.detail && <details key={check.name} className="check"><summary>{T(`${check.name} 说了什么`, `What ${check.name} said`)}</summary><pre>{check.detail}</pre></details>)}
    {!plan.available && plan.reason !== last?.reason && (!last || isUndone(task)) && <p className="h">{plan.reason}</p>}
    {hands && (plan.agents.length ? <div className="acts"><Select value={chosen} onChange={(e) => setAgent(e.target.value)} aria-label={T("交给谁", "Who")}>{plan.agents.map((id) => <option key={id} value={id}>{agentName(desk, id)}</option>)}</Select>
      <button type="button" disabled={wait} onClick={() => void act(async () => { await api(`${urlOf(task.task_id)}/agent`, "POST", { target_agent: chosen }); await desk.refresh(); await read(); })}>{T("让它去掉", "Have it taken out")}</button></div>
      : <p className="h">{T("画布上没有可以改代码的 Agent。", "No agent on the canvas may change the code.")}</p>)}
    {plan.available && <div className="acts">
      <button type="button" className={hands ? "ghost" : ""} disabled={wait} onClick={() => then(back ? { restore: true } : {})}><Icon name="back" size={14} />{failed ? T("再试一次", "Try again") : back ? T("放回来", "Put it back") : T("撤销", "Undo")}</button>
      {failed && failed.status !== "CONFLICT" && plan.checks && !PHONE && <button type="button" className="ghost" disabled={wait} onClick={() => then({ restore: back, unchecked: true })}>{back ? T("不检查，直接放回来", "Put it back unchecked") : T("不检查，直接撤销", "Undo it unchecked")}</button>}</div>}
  </div>;
}
