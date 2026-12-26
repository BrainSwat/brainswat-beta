import { useState } from "react";
import { agentName, type Desk } from "./Actions";
import { api, q } from "./api";
import { PHONE } from "./frame";
import { T, clock } from "./i18n";
import { OpenSession, branchGone } from "./TaskExtras";
import { Agreement, LevelChoice, usePermission } from "./Permission";
import { LEVELS, levelName, levelOf, sending } from "./permissionText";
import type { Command, Level, TaskDetail, TaskEvent } from "./types";
import { useAct, useSay } from "./ui";
import { DROP, sure, Select } from "./controls";
import { isUndone } from "./flow";

const askedFor = (p: Record<string, any>): Level | undefined => LEVELS.find((level) => level === (p.needs_permission ?? p.digest?.needs_permission)?.level);

/** What one event of the task means to a reader; null for the ones that only the system cares about. */
export function step(ev: TaskEvent, name: (id: string) => string): { text: string; tone: "" | "ok" | "wait" } | null {
  const p = ev.payload ?? {};
  const who = name(String(p.target_agent ?? p.agent_id ?? ""));
  const why = ev.summary ? T(`：${ev.summary}`, `: ${ev.summary}`) : "";
  const say = (zh: string, en: string, tone: "" | "ok" | "wait" = "") => ({ text: T(zh, en), tone });
  switch (ev.event_type) {
    case "task.created": return say(`交给 ${who}`, `Given to ${who}`);
    case "task.approved": return say("你同意开始", "You gave the go-ahead");
    case "task.permission_granted": return LEVELS.includes(p.level) ? say(`你允许了「${levelName(p.level)}」`, `You allowed “${levelName(p.level)}”`) : null;
    case "task.leased": return say(`${who} 开始做第 ${ev.attempt_no} 次`, `${who} started attempt ${ev.attempt_no}`);
    case "task.progress":
      if (p.stage === "VERIFYING" || ev.summary?.startsWith("Running Verification")) return say("运行验收命令", "Running the checks");
      if (ev.summary?.startsWith("Local fast-fix")) return say("验收没过，它在修", "A check failed; it is fixing that");
      return null;
    case "task.submitted": return ev.payload?.goes_on ? say("做完这一轮，接着做你说的", "Finished this round, going on with what you said") : say("做完了，等审查", "Finished, waiting for review");
    case "task.needs_decision": case "task.escalated":
      if (p.kind === "scope_override") return say("同意了范围以外的改动", "Changes outside its scope were allowed");
      if (askedFor(p)) return say(`停下了，需要「${levelName(askedFor(p)!)}」`, `Stopped: it needs “${levelName(askedFor(p)!)}”`, "wait");
      return { text: T("要你决定", "Needs your decision") + why, tone: "wait" };
    case "task.failed_retryable": return say(`第 ${ev.attempt_no} 次没做成，会再试`, `Attempt ${ev.attempt_no} failed; it tries again`, "wait");
    case "task.environment_retry": return say("电脑或网络出了问题，会再试", "The computer or network had a problem; it tries again", "wait");
    case "task.failed_exhausted": return say("次数用完，没做成", "Out of attempts, not done", "wait");
    case "task.quota_rerouted": return say(`额度用完，改由 ${name(p.target_agent)} 做`, `Out of quota, given to ${name(p.target_agent)}`);
    case "task.quota_stuck": return say(`${who} 额度用完`, `${who} is out of quota`, "wait");
    case "task.quota_wait_released": return say("额度恢复，继续排队", "Quota is back, queued again");
    case "task.merge_verifying": return say("合入前再跑一遍验收", "Running the checks on the merged code");
    case "task.merge_conflict": return say("和别的改动冲突", "Conflicts with other changes", "wait");
    case "task.undone": return say("已撤销，它的改动去掉了", "Undone: its change is out again");
    case "task.undo_stopped": return p.action === "RESTORE" ? say("没能放回来，什么都没变", "It could not be put back; nothing was changed", "wait") : say("没撤成，什么都没变", "It was not undone; nothing was changed", "wait");
    case "task.accepted": return p.restored ? say("放回来了", "Put back", "ok") : p.exploration ? say("探索已收下，没有合入", "Exploration accepted, not merged", "ok") : say("已批准并合入", "Approved and merged", "ok");
    case "task.rejected": return { text: T("打回重做", "Sent back") + why, tone: "wait" };
    case "task.cancelled": return say("已取消", "Cancelled", "wait"); // stands out, or a stopped task looks as if it had just ended
    case "task.dropped": return say("已放弃", "Dropped");
    case "task.exploration_branch_deleted": return say("探索的分支已删除", "The exploration's branch was deleted");
    case "task.policy_blocked": return { text: T("被规则拦下", "Stopped by a rule") + why, tone: "wait" };
    default: return null;
  }
}

const RESULT: Record<string, [string, string]> = {
  SUCCESS: ["做完了", "finished"], FAILED_EXECUTOR: ["没做成", "failed"], FAILED_VERIFICATION: ["验收没过", "checks failed"], BLOCKED: ["卡住了", "blocked"],
  NEEDS_DECISION: ["要你决定", "needed a decision"], RUNNING: ["进行中", "running"], LEASED: ["刚开始", "starting"], CANCELLED: ["已取消", "cancelled"],
  FAILED_POLICY: ["被规则拦下", "stopped by a rule"], FAILED_ENVIRONMENT: ["环境出错", "environment error"], TIMED_OUT: ["超时", "timed out"], EXPIRED: ["失去联系", "lost contact"], ABANDONED: ["中途停下", "stopped midway"],
};
const LOGS: Record<string, [string, string]> = { "prompt.md": ["给它的完整要求", "Everything it was told"], "transcript.log": ["它的操作记录", "What it ran"] };
/** An attempt's result in a word. */
export const resultOf = (status: string): string => T(...(RESULT[status] ?? ["没做成", "failed"]));
export const took = (from?: string | null, to?: string | null): string => {
  const s = from && to ? Math.round((Date.parse(to) - Date.parse(from)) / 1000) : NaN;
  return !Number.isFinite(s) ? "" : s < 90 ? T(`${s} 秒`, `${s} s`) : T(`${Math.round(s / 60)} 分钟`, `${Math.round(s / 60)} min`);
};

/** The newest attempt that left a session; the button for it stands outside the attempts. */
export const sessionAttempt = (detail: TaskDetail) => detail.attempts.find((a) => a.report?.session_id);

/** How the task went: its steps, every attempt, and the logs of each. */
export function Process({ detail, desk }: { detail: TaskDetail; desk: Desk }) {
  const name = (id: string) => agentName(desk, id) || T("执行者", "an agent");
  const steps = detail.events.map((ev) => ({ ev, s: step(ev, name) })).filter((x) => x.s);
  const shown = steps.filter((x, i) => x.s!.text !== steps[i - 1]?.s!.text);
  return <>
    {shown.length > 0 && <details><summary>{T(`过程，${shown.length} 步`, `How it went, ${shown.length} steps`)}</summary>
      {shown.map(({ ev, s }) => <div key={ev.event_id} className={`st ${s!.tone}`}><i /><span className="grow">{s!.text}</span><time>{clock(ev.occurred_at)}</time></div>)}</details>}
    {detail.attempts.map((a) => {
      const logs = detail.logs.filter((log) => log.attempt_no === a.attempt_no && log.content);
      const u = a.report?.metrics;
      return <details key={a.attempt_no}><summary>{[T(`第 ${a.attempt_no} 次`, `Attempt ${a.attempt_no}`), name(a.agent_id), T(...(RESULT[a.status] ?? [a.status, a.status])), took(a.started_at, a.finished_at)].filter(Boolean).join(" · ")}</summary>
        {(a.report?.model || a.report?.git?.branch) && <p className="h">{[a.report.model, a.report.reasoning_effort].filter(Boolean).join(" · ")}{a.report.git?.branch && <> <code>{a.report.git.branch}</code></>}{u?.output_tokens ? T(` 输出 ${u.output_tokens.toLocaleString()} token`, ` ${u.output_tokens.toLocaleString()} tokens out`) : ""}</p>}
        {a.report?.blockers?.map((b, i) => <p className="h" key={i}>{b}</p>)}
        {logs.map((log) => <details key={log.artifact_id}><summary>{LOGS[log.filename] ? T(...LOGS[log.filename]!) : <code>{log.filename}</code>}</summary>
          <pre>{log.content}</pre>{log.truncated && <p className="h">{T("太长，只显示了一部分。", "Too long; only part of it is shown.")}</p>}</details>)}
        {!logs.length && <p className="h">{T("没有日志。", "No logs.")}</p>}
        {a !== sessionAttempt(detail) && <OpenSession attempt={a} taskId={detail.task.task_id} desk={desk} />}
      </details>;
    })}
  </>;
}

export const CAN_REDO = ["NEEDS_DECISION", "FAILED_EXHAUSTED", "CANCELLED", "MERGE_CONFLICT", "FAILED_EXECUTOR", "FAILED_RETRYABLE"];
const ENDED = ["ACCEPTED", "DROPPED", "CANCELLED", "FAILED_EXHAUSTED"];

/** Do it again (who, from where, with which checks), ask for more after it is in, drop it, put it away. */
export function Again({ detail, desk, onOpen }: { detail: TaskDetail; desk: Desk; onOpen: (taskId: string) => void }) {
  const { task } = detail;
  const old = task.spec.verification?.commands ?? [];
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState("last");
  const [agent, setAgent] = useState(task.target_agent);
  const [text, setText] = useState("");
  const [commands, setCommands] = useState<Command[]>(old);
  const { busy, act } = useAct();
  const say = useSay();
  const redo = CAN_REDO.includes(task.status);
  const more = task.status === "ACCEPTED" && !branchGone(desk, task.task_id); // nothing to go on from without the branch
  const url = `/api/live/tasks/${q(task.task_id)}`;
  const [level, setLevel] = useState<Level | null>(null);
  const permission = usePermission(open && !PHONE ? agent : null, desk);
  const auto = levelOf(task, permission);
  const plan = sending(permission, agentName(desk, agent), auto === "read" ? null : level, auto);
  const agents = desk.entities.filter((e) => e.kind === "agent" && desk.ws.snap.workers.some((w) => w.agent_id === (e.agent_id ?? e.id)));
  const pushed = detail.attempts.filter((a) => a.report?.git?.pushed);

  const send = () => act(async () => {
    if (more) {
      const made = await api<{ task_id: string }>(`${url}/continue`, "POST", { project_id: desk.projectId, message: text, next_target_agent: agent, ...plan.body });
      say(T("已加一个接着做的任务", "Added a task that goes on from here"));
      await desk.refresh();
      onOpen(made.task_id);
      return;
    }
    const kept = commands.filter((c) => c.cmd.trim());
    const changed = JSON.stringify(kept) !== JSON.stringify(old);
    await api(`${url}/retry`, "POST", {
      project_id: desk.projectId, next_target_agent: agent, ...(text.trim() ? { feedback: text.trim() } : {}),
      ...(from === "base" ? { from_base: true } : from === "last" ? {} : { resume_from_attempt: Number(from) }),
      ...plan.body, ...(changed ? { spec_patch: { verification: { ...task.spec.verification, commands: kept } } } : {}),
    });
    say(T("已重新排队", "Queued again"));
    setOpen(false);
    await desk.refresh();
  });
  const simple = (path: string, body: object, done: string) => void act(async () => { await api(`${url}/${path}`, "POST", { project_id: desk.projectId, ...body }); say(done); await desk.refresh(); });

  if (open) return <form className="inline again" onSubmit={(e) => { e.preventDefault(); if (!plan.agrees) void send(); }}>
    <h3>{more ? T("接着做", "Go on from here") : T("再做一次", "Do it again")}</h3>
    <textarea autoFocus value={text} onChange={(e) => setText(e.target.value)} aria-label={more ? T("还要做什么", "What else") : T("这次要注意什么", "What to do differently")}
      placeholder={more ? T("还要做什么？", "What else should it do?") : T("这次要注意什么？可以不填", "What should it do differently? Optional")} />
    <label>{T("谁来做", "Who")}<Select value={agent} onChange={(e) => setAgent(e.target.value)}>{agents.map((e) => <option key={e.id} value={e.agent_id ?? e.id}>{e.name}</option>)}
      {!agents.some((e) => (e.agent_id ?? e.id) === agent) && <option value={agent}>{agentName(desk, agent)}</option>}</Select></label>
    {redo && isUndone(task) && <p className="h">{T("上次的改动已经撤销，会从现在的代码重新做。", "The last attempt's change was undone, so it starts again from the present code.")}</p>}
    {redo && !isUndone(task) && <label>{T("从哪里开始", "Start from")}<Select value={from} onChange={(e) => setFrom(e.target.value)}>
      <option value="last">{T("接着上一次的代码", "The last attempt's code")}</option>
      {pushed.slice(1).map((a) => <option key={a.attempt_no} value={a.attempt_no}>{T(`接着第 ${a.attempt_no} 次的代码`, `The code of attempt ${a.attempt_no}`)}</option>)}
      <option value="base">{T("从头做，不要之前的代码", "From scratch, without the earlier code")}</option></Select></label>}
    {auto === "read" ? <p className="h">{T("这个任务只能看。要改代码，另派一个任务。", "This task only looks. To change code, hand over a new one.")}</p>
      : !PHONE && <label>{T("权限", "Permission")}<LevelChoice value={level} auto={auto} levels={LEVELS.slice(1)} permission={permission} onPick={setLevel} /></label>}
    {redo && !PHONE && <details><summary>{T("改验收命令", "Change the checks")}</summary>
      {commands.map((c, i) => <input key={i} value={c.cmd} aria-label={T(`命令 ${i + 1}`, `Command ${i + 1}`)} onChange={(e) => setCommands((now) => now.map((x, n) => (n === i ? { ...x, cmd: e.target.value } : x)))} />)}
      <button type="button" className="more" onClick={() => setCommands((now) => [...now, { name: `check-${now.length + 1}`, cmd: "", required: true }])}>{T("加一条", "Add one")}</button>
      <p className="h">{T("只影响这个任务。清空一条就是去掉它。", "Only for this task. Empty a line to remove it.")}</p></details>}
    <Agreement plan={plan} />
    <div className="acts">{plan.agrees // Enter in a field sends the form; agreeing takes a click on the button that says so
      ? <button key="agree" type="button" className="pri" disabled={busy || (more && !text.trim())} onClick={() => void send()}>{more ? T("同意并开始", "Agree and start") : T("同意并再做一次", "Agree and do it again")}</button>
      : <button key="send" className="pri" disabled={busy || plan.blocked || (more && !text.trim())}>{more ? T("开始", "Start") : T("再做一次", "Do it again")}</button>}
      <button type="button" className="ghost" onClick={() => setOpen(false)}>{T("取消", "Cancel")}</button></div>
  </form>;
  return <div className="acts foot">
    {(redo || more) && <button onClick={() => setOpen(true)}>{more ? T("接着做…", "Go on from here…") : T("再做一次…", "Do it again…")}</button>}
    {!ENDED.includes(task.status) && <button className="ghost" disabled={busy} onClick={async () => {
      if (await sure(DROP())) simple("drop", {}, T("已放弃", "Dropped"));
    }}>{T("放弃这个任务", "Drop it")}</button>}
    {ENDED.includes(task.status) && !PHONE && <button className="ghost" disabled={busy} onClick={() => simple("archive", { archived: !task.archived_at }, task.archived_at ? T("已放回来", "Back in the list") : T("已归档", "Archived"))}>{task.archived_at ? T("取消归档", "Unarchive") : T("归档", "Archive")}</button>}
  </div>;
}
