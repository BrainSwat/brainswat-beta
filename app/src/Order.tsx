import { useState } from "react";
import { agentName, type Desk } from "./Actions";
import { AgentMark, productOf } from "./Agent";
import { isReviewed, isUndone, phase } from "./flow";
import { T, clock } from "./i18n";
import { Rail } from "./Marks";
import type { Line } from "./model";
import { NODE_H, PAD, type Order } from "./sequence";
import { standOf } from "./TaskDialog";
import type { InboxItem, Task } from "./types";

/** Where one task stands, in the words of the cards; a task that waits names what it waits for. */
export function standing(task: Task, all: Task[], inbox: InboxItem[], reviewed = false): Line {
  const say = (tone: Line["tone"]): Line => ({ tone, text: standOf(task) });
  switch (task.status) {
    case "BLOCKED_DEPS": case "QUEUED": {
      const ahead = (task.depends_on ?? []).flatMap((id) => all.find((t) => t.task_id === id) ?? []).filter((t) => t.status !== "ACCEPTED" && t !== task);
      const gone = ahead.find((t) => ["CANCELLED", "DROPPED"].includes(t.status));
      if (gone && isUndone(gone)) return { tone: "wait", text: T(`前面的「${gone.title}」已撤销`, `“${gone.title}” before it was undone`) };
      if (gone) return { tone: "wait", text: T(`前面的「${gone.title}」已放弃`, `“${gone.title}” before it was dropped`) };
      if (ahead.length) {
        const [first, rest] = [ahead[0]!.title, ahead.length - 1];
        return { tone: "idle", text: rest ? T(`等 ${ahead.length} 个任务：${ahead.map((t) => t.title).join("、")}`, `Waits for ${ahead.length} tasks: ${ahead.map((t) => t.title).join(", ")}`) : T(`等「${first}」`, `Waits for “${first}”`) };
      }
      if (task.permission?.waiting) return { tone: "wait", text: standOf(task) };
      if (task.waiting?.reason === "balance") return { tone: "wait", text: T("余额用完，等充值", "No balance left; waits for a top-up") };
      if (task.waiting?.reason === "agent_busy") return { tone: "idle", text: T("排队中：它在做别的任务", "Queued: its agent is at another task") };
      const reset = task.waiting?.resets_at;
      return reset ? { tone: inbox.some((i) => i.task_ids?.includes(task.task_id)) ? "wait" : "idle", text: T(`额度用完，${clock(reset)} 继续`, `Out of quota, goes on at ${clock(reset)}`) } : say("idle");
    }
    case "RUNNING": case "LEASED": return task.stage === "VERIFYING" ? { tone: "run", text: T("正在验收", "Being checked") } : say("run");
    case "MERGE_VERIFYING": return say("run");
    case "IN_REVIEW": return inbox.some((i) => i.task_id === task.task_id) ? { tone: "wait", text: T("等你批准", "Waits for your approval") }
      : reviewed ? { tone: "run", text: T("规划者在审查", "The orchestrator reviews it") } : { tone: "idle", text: T("等规划者审查", "Waits for the orchestrator's review") };
    case "ACCEPTED": return say("ok");
    default: return say("wait");
  }
}

/** The tasks of the open batches and what waits for what. `lit` is the agent pointed at, here or on its card. */
export function TaskOrder({ order, at, desk, lit, onLit, onFold }: {
  order: Order; at: { x: number; y: number }; desk: Desk; lit: string | null; onLit: (agent: string | null) => void; onFold: () => void;
}) {
  const [near, setNear] = useState<string | null>(null);
  const { workers } = desk.ws.snap;
  return (
    <section id="order" aria-label={T("任务先后", "Task order")} style={{ left: at.x, top: at.y, width: order.w, height: order.h }}>
      <header><h3>{T("任务先后", "Task order")}</h3><button className="ghost" onClick={onFold}>{T("收起", "Hide")}</button></header>
      {order.parts.map(({ run, tasks, top, drawing }) => {
        const by = new Map(tasks.map((t) => [t.task_id, t]));
        const left = (order.w - drawing.w) / 2;
        return <div key={run.run_id}>
          {order.parts.length > 1 && <h4 style={{ top: top - 26, left: PAD, right: PAD }} title={run.title}>{run.title}</h4>}
          <div className="plot" style={{ left, top, width: drawing.w, height: drawing.h }}>
            <svg aria-hidden="true">{drawing.pieces.map((p) => {
              const past = p.links.every(([from]) => by.get(from)!.status === "ACCEPTED");
              return <g key={p.d} className={near && p.links.some((l) => l.includes(near)) ? "lit" : past ? "past" : ""}>
                <path d={p.d} />{p.tip && <path className="point" d={`M${p.tip.x} ${p.tip.y}l-4.500-7.500h9z`} />}</g>;
            })}</svg>
            {drawing.nodes.map(({ id, x, y }) => {
              const task = by.get(id)!;
              const entity = desk.entities.find((e) => (e.agent_id ?? e.id) === task.target_agent);
              const worker = workers.find((w) => w.agent_id === task.target_agent);
              const planner = desk.ws.brains.find((b) => b.brain_id === run.owner_brain_id && !b.revoked_at);
              const now = phase(task, desk.ws.inbox);
              const { text } = standing(task, run.tasks, desk.ws.inbox, isReviewed(task, planner, desk.projectId));
              const who = agentName(desk, task.target_agent);
              const on = () => { setNear(id); onLit(task.target_agent); };
              const off = () => { setNear(null); onLit(null); };
              return <button key={id} data-task={id} className={`mini m-${now.mood} ${lit === task.target_agent ? "kin" : ""}`} onClick={() => desk.openTask(id)}
                style={{ left: x, top: y, width: drawing.nodeW, height: NODE_H, "--kin": `var(--p-${productOf(entity, worker)})` } as React.CSSProperties}
                aria-label={T(`${task.title}，${who}，${text}`, `${task.title}, ${who}, ${text}`)} title={`${task.title}\n${who} · ${text}`}
                onMouseEnter={on} onMouseLeave={off} onFocus={on} onBlur={off}>
                <AgentMark entity={entity} worker={worker} small /><b>{task.title}</b><span>{text}</span><Rail task={task} now={now} small />
              </button>;
            })}
          </div>
        </div>;
      })}
    </section>
  );
}
