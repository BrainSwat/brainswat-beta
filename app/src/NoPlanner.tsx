// Nobody plans in this project, so nothing can be sent: said at the box to write in, with what changes it.
import { useState } from "react";
import type { Desk } from "./Actions";
import { api, q } from "./api";
import { Menu } from "./controls";
import { PHONE } from "./frame";
import { T } from "./i18n";
import { connecting, useConnections } from "./Knobs";
import { State } from "./State";
import { AddToCanvas } from "./Team";
import { PLANNERS } from "./Tools";
import type { Entity, Worker } from "./types";
import { useSay } from "./ui";

/** `can`: who may plan at once. `known`: no agent of the canvas is of a kind that could, also not later. */
export function plannersToBe(agents: Entity[], workers: Worker[]): { can: Entity[]; known: boolean; text: string } {
  const all = agents.map((agent) => ({ agent, worker: workers.find((w) => w.agent_id === (agent.agent_id ?? agent.id)) }))
    .map((x) => ({ ...x, able: PLANNERS.includes(x.worker?.executor_type ?? x.agent.provider?.type ?? "") && x.worker?.no_planner?.code !== "cannot_plan_elsewhere" }));
  const can = all.filter((x) => x.able && !x.worker?.no_planner).map((x) => x.agent);
  const held = all.find((x) => x.able); // of the right kind, but not as things are: its computer is off, or it is not signed in
  const none = T("这个项目没有规划者，消息发不出去。", "This project has no orchestrator, so nothing can be sent.");
  return { can, known: all.length > 0 && !held, text: !all.length ? T("还没有 Agent，消息发不出去。", "Nothing can be sent before there is an agent.") : can.length ? none
    : held ? T(`${none}${held.agent.name}：${held.worker!.no_planner!.text}`, `${none} ${held.agent.name}: ${held.worker!.no_planner!.text}`)
      : T("画布上的 Agent 只能执行，不能规划。加上 Claude Code、Codex、AGY 或 DeepSeek Harness。", "The agents here can only work, not plan. Add Claude Code, Codex, AGY or DeepSeek Harness.") };
}

export function NoPlanner({ desk, can, text }: { desk: Desk; can: Entity[]; text: string }) {
  const say = useSay();
  const [adding, setAdding] = useState(false);
  const busy = useConnections().some((id) => can.some((agent) => agent.id === id));
  const choose = (agent: Entity) => void connecting(agent.id, async () => {
    try { await api(`/api/live/projects/${q(desk.projectId)}/planner`, "PUT", { agent_id: agent.id, plans: true }); } catch (err) { say((err as Error).message, true); }
    await desk.refresh();
  });
  const name = (agent: Entity) => T(`让 ${agent.name} 规划`, `Let ${agent.name} plan`);
  return <div className="ask nobody" role="status"><State is="you" size={14} /><span>{busy ? T("正在接通规划者…", "Connecting the orchestrator…") : text}</span>
    {!busy && !PHONE && (!can.length ? <button type="button" onClick={() => setAdding(true)}>{T("添加 Agent", "Add an agent")}</button>
      : can.length === 1 ? <button type="button" onClick={() => choose(can[0]!)}>{name(can[0]!)}</button>
        : <Menu align="end" trigger={<button type="button">{T("选一个来规划", "Choose who plans")}</button>} entries={can.map((agent) => ({ id: agent.id, label: agent.name, onPick: () => choose(agent) }))} />)}
    {adding && <AddToCanvas desk={desk} onClose={() => setAdding(false)} />}</div>;
}
