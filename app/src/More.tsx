import { useState, type ReactNode } from "react";
import { agentName, type Desk } from "./Actions";
import { api, q, useRead } from "./api";
import { T } from "./i18n";
import { LetIn } from "./LetIn";
import { fetchNewest, syncUrl } from "./newest";
import { syncLine } from "./placeText";
import { usePlaces } from "./Sources";
import type { Memory, Note, Project, Schedule, Snapshot, SyncPlan, Tailnet, TimerRule } from "./types";
import { stageOf } from "./tailnetText";
import { useAct, useCopy, useSay } from "./ui";
import { sure, Select } from "./controls";

/* ---------------- newest code ---------------- */

export function Sync({ project, desk }: { project: Project; desk: Desk }) {
  const url = syncUrl(project.project_id);
  const { data: plan, read } = useRead<SyncPlan>(`${url}?changes=true`);
  const { data: who } = useRead<{ agents: string[] }>(`${url}-agents`);
  const [agent, setAgent] = useState("");
  const { busy, act } = useAct();
  const say = useSay();
  const places = usePlaces(project.project_id);
  if (!plan || (!plan.kind && !plan.sources?.length)) return null;

  const run = () => void act(async () => {
    try { say((await fetchNewest(project.project_id)).text); } finally { await Promise.all([read(), desk.refresh()]); }
  });

  const open = plan.open_sync?.status === "CONFLICT" ? plan.open_sync : null;
  const ended = open?.task && ["CANCELLED", "DROPPED", "FAILED_EXHAUSTED"].includes(open.task.status);
  const agents = who?.agents ?? [];
  const chosen = agent || agents[0] || "";
  const from = plan.details.url ?? plan.details.path ?? "";
  return <>
    <h4>{T("最新代码", "Newest code")}</h4>
    {plan.sources?.length ? <>
      <p className="h">{plan.available || plan.reason_code === "up_to_date" ? T("所有地方的新代码一起拿进来；有一个拿不到，就都先不拿。", "New code from every place comes in together. If one cannot be read, none of it does.")
        : plan.sources.some((s) => s.state === "FAILED") ? T("有地方读不到。在它能读之前，哪里的新代码都不拿。", "One place cannot be read. Until it can, no new code comes in from any of them.") : plan.reason}</p>
      <ul className="joint">{plan.sources.map((s) => <li key={s.source_id}><b>{s.folder}</b><span className={s.state === "FAILED" ? "err" : ""}>{syncLine(s, places?.some((p) => p.source_id === s.source_id && p.kind === "folder"))}</span></li>)}</ul></>
      : <p className="h">{plan.available
      ? plan.behind ? T(`${from} 有 ${plan.behind} 个新提交，Agent 还没看到。`, `${from} has ${plan.behind} new ${plan.behind === 1 ? "commit" : "commits"} the agents have not seen.`)
        : T(`从 ${from} 拿最新代码给 Agent 用。`, `Bring the newest code from ${from} to the agents.`)
      : plan.reason_code === "up_to_date" ? T("Agent 用的就是最新代码。", "The agents work from the newest code.") : plan.reason}</p>}
    {!!plan.details.uncommitted && <p className="h">{T(`那里有 ${plan.details.uncommitted} 处改动还没有提交，Agent 看不到。提交后再拿一次。`, `${plan.details.uncommitted} ${plan.details.uncommitted === 1 ? "change there is" : "changes there are"} not committed, so the agents do not see ${plan.details.uncommitted === 1 ? "it" : "them"}. Commit, then get the newest code.`)}</p>}
    {plan.available && !open && <div className="acts"><button disabled={busy} onClick={run}>{busy ? T("正在拿…", "Fetching…") : T("拿最新代码", "Get the newest code")}</button></div>}
    {open && <div className="ask"><b>{T("最新代码和 Agent 的改动冲突", "The newest code conflicts with the agents' changes")}</b><p>{(open.conflict_files ?? []).join("\n")}</p>
      {open.task && !ended ? <div className="acts"><button onClick={() => desk.openTask(open.task!.task_id)}>{T("正在解决，看任务", "Being resolved: open the task")}</button></div>
        : agents.length ? <div className="acts"><Select value={chosen} onChange={(e) => setAgent(e.target.value)} aria-label={T("交给谁", "Who")}>{agents.map((id) => <option key={id} value={id}>{agentName(desk, id)}</option>)}</Select>
          <button disabled={busy} onClick={() => void act(async () => {
            await api(`${url}/conflict-task`, "POST", { sync_id: open.sync_id, target_agent: chosen });
            await Promise.all([read(), desk.refresh()]);
          })}>{T("让它解决", "Have it resolved")}</button></div>
          : <p>{T("画布上没有可以改代码的 Agent。", "No agent on the canvas may change the code.")}</p>}
      {(!open.task || ended) && <><p className="h">{T("也可以在你自己那边改好，再拿一次。", "Or settle it in your own code and fetch it again.")}</p>
        <div className="acts"><button disabled={busy || !plan.available} onClick={run}>{busy ? T("正在拿…", "Fetching…") : T("再拿一次", "Fetch it again")}</button></div></>}</div>}
  </>;
}

/* ---------------- automation ---------------- */

const DAYS: [string, string][] = [["一", "Mon"], ["二", "Tue"], ["三", "Wed"], ["四", "Thu"], ["五", "Fri"], ["六", "Sat"], ["日", "Sun"]];
const LEVELS: [string, string, string][] = [["suggest", "先问我", "Ask me first"], ["semi", "半自动", "Semi-auto"], ["full", "全自动", "Full auto"]];

export function when(s: Schedule): string {
  if (s.kind === "hours") return T(`每 ${s.every} 小时`, `Every ${s.every} hours`);
  if (s.kind === "daily") return T(`每天 ${s.time}`, `Every day at ${s.time}`);
  const days = s.days.map((d) => T(...DAYS[d - 1]!));
  return T(`每周${days.join("、")} ${s.time}`, `${days.join(", ")} at ${s.time}`);
}

const FIRED = (rule: TimerRule): string => {
  const last = rule.recent_fires[0];
  if (!last) return T("还没有跑过", "Has not run yet");
  if (last.outcome !== "started") return T("上次没有开工", "Did not start last time") + (last.reason ? T(`：${last.reason}`, `: ${last.reason}`) : "");
  return T("上次已开工", "Started last time");
};

function RuleForm({ rule, onSave, onCancel, busy }: { rule: TimerRule | null; busy: boolean; onCancel: () => void; onSave: (body: unknown) => void }) {
  const old = rule?.schedule;
  const [goal, setGoal] = useState(rule?.goal ?? "");
  const [kind, setKind] = useState<Schedule["kind"]>(old?.kind ?? "daily");
  const [time, setTime] = useState(old && old.kind !== "hours" ? old.time : "09:00");
  const [every, setEvery] = useState(old?.kind === "hours" ? old.every : 6);
  const [days, setDays] = useState(old?.kind === "weekly" ? old.days : [1, 2, 3, 4, 5]);
  const [autonomy, setAutonomy] = useState(rule?.autonomy ?? "suggest");
  const schedule: Schedule = kind === "hours" ? { kind, every } : kind === "daily" ? { kind, time } : { kind, time, days };
  const ok = goal.trim() && (kind === "hours" ? every >= 1 && every <= 168 : time) && (kind !== "weekly" || days.length);
  return <form className="inline" onSubmit={(e) => { e.preventDefault(); onSave({
    name: rule && rule.goal === goal.trim() ? rule.name : goal.trim().split("\n")[0]!.slice(0, 80), goal: goal.trim(), schedule, autonomy, failure_limit: rule?.failure_limit ?? 3,
  }); }}>
    <textarea rows={3} autoFocus maxLength={4000} value={goal} onChange={(e) => setGoal(e.target.value)} aria-label={T("要做什么", "What to do")} placeholder={T("到点要做什么？例如：跑一遍检查，修好失败的测试", "What should happen? For example: run the checks and fix failing tests")} />
    <div className="pair"><Select value={kind} onChange={(e) => setKind(e.target.value as Schedule["kind"])} aria-label={T("多久一次", "How often")}>
      <option value="daily">{T("每天", "Every day")}</option><option value="weekly">{T("每周", "Every week")}</option><option value="hours">{T("每隔几小时", "Every few hours")}</option></Select>
      {kind === "hours" ? <input type="number" min={1} max={168} value={every} onChange={(e) => setEvery(Number(e.target.value))} aria-label={T("小时", "Hours")} />
        : <input type="time" value={time} onChange={(e) => setTime(e.target.value)} aria-label={T("时间", "Time")} />}</div>
    {kind === "weekly" && <div className="days">{DAYS.map((d, i) => <label key={i}><input type="checkbox" checked={days.includes(i + 1)} onChange={() => setDays((now) => (now.includes(i + 1) ? now.filter((n) => n !== i + 1) : [...now, i + 1].sort()))} />{T(...d)}</label>)}</div>}
    <Select value={autonomy} onChange={(e) => setAutonomy(e.target.value)} aria-label={T("自主程度", "Autonomy")}>{LEVELS.map(([v, zh, en]) => <option key={v} value={v}>{T(zh, en)}</option>)}</Select>
    <div className="acts"><button className="pri" disabled={busy || !ok}>{T("保存", "Save")}</button><button type="button" className="ghost" onClick={onCancel}>{T("取消", "Cancel")}</button></div>
  </form>;
}

export function Automation({ projectId }: { projectId: string }) {
  const url = `/api/live/projects/${q(projectId)}/timer-rules`;
  const { data, error, read } = useRead<{ rules: TimerRule[]; time_zone: string }>(url);
  const [editing, setEditing] = useState<string | null>(null);
  const { busy, act } = useAct();
  const say = useSay();
  const one = (rule: TimerRule) => `/api/live/timer-rules/${q(rule.rule_id)}`;
  const send = (path: string, method: string, body?: unknown) => act(async () => { await api(path, method, body); setEditing(null); await read(); });
  return <>
    <h4>{T("定时开工", "Scheduled work")}</h4>
    {error && <p className="err">{error}</p>}
    {data?.rules.map((rule) => editing === rule.rule_id
      ? <RuleForm key={rule.rule_id} rule={rule} busy={busy} onCancel={() => setEditing(null)} onSave={(body) => void send(one(rule), "PATCH", body)} />
      : <div key={rule.rule_id} className="rule"><label className="o"><input type="checkbox" checked={rule.enabled} onChange={() => void send(`${one(rule)}/${rule.enabled ? "disable" : "enable"}`, "POST")} />
        <span>{rule.name}<small>{when(rule.schedule)}{rule.next_fire_local && T(`，下次 ${rule.next_fire_local.slice(5)}`, `, next ${rule.next_fire_local.slice(5)}`)}</small>
          <small>{!rule.enabled && rule.disabled_reason === "failure_limit" ? T(`连续失败 ${rule.consecutive_failures} 次，已自动关掉`, `Switched off after ${rule.consecutive_failures} failures in a row`) : FIRED(rule)}</small></span></label>
        <div className="acts"><button onClick={() => void act(async () => {
          const { fire } = await api<{ fire: { outcome: string; reason: string | null } }>(`${one(rule)}/run-now`, "POST");
          await read();
          say(fire.outcome === "started" ? T("已开工", "Started") : fire.reason ?? T("这次没有开工", "It did not start"));
        })}>{T("现在就跑", "Run now")}</button><button onClick={() => setEditing(rule.rule_id)}>{T("改", "Edit")}</button>
          <button onClick={async () => { if (await sure({ title: T(`删除「${rule.name}」？`, `Delete “${rule.name}”?`), act: T("删除", "Delete"), danger: true })) void send(one(rule), "DELETE"); }}>{T("删除", "Delete")}</button></div></div>)}
    {editing === "new" ? <RuleForm rule={null} busy={busy} onCancel={() => setEditing(null)} onSave={(body) => void send(url, "POST", body)} />
      : <div className="acts"><button onClick={() => setEditing("new")}>{T("加一条", "Add one")}</button></div>}
    {!!data?.rules.length && <p className="h">{T(`时间按运行 BrainSwat 的电脑（${data.time_zone}）。`, `Times are those of the computer that runs BrainSwat (${data.time_zone}).`)}</p>}
  </>;
}

/* ---------------- memory ---------------- */

export function Memories({ projectId }: { projectId: string }) {
  const url = `/api/live/projects/${q(projectId)}/memory`;
  const { data, error, read } = useRead<Memory>(url);
  const [text, setText] = useState("");
  const [scope, setScope] = useState<"project" | "service">("project");
  const [editing, setEditing] = useState<Note | null>(null);
  const { busy, act } = useAct();
  const send = (path: string, method: string, body?: unknown, after?: () => void) => void act(async () => { await api(path, method, body); after?.(); await read(); });
  const one = (note: Note) => `/api/live/memory/${q(note.note_id)}`;
  const layer = (name: "project" | "service", title: string) => data && data[name].length > 0 && <><p className="h">{title}</p>
    {data[name].map((note) => editing?.note_id === note.note_id
      ? <form key={note.note_id} className="inline" onSubmit={(e) => { e.preventDefault(); send(one(note), "PATCH", { text: editing.text }, () => setEditing(null)); }}>
        <textarea rows={2} autoFocus maxLength={data.max_chars} value={editing.text} onChange={(e) => setEditing({ ...editing, text: e.target.value })} aria-label={T("内容", "Text")} />
        <div className="acts"><button disabled={busy || !editing.text.trim()}>{T("保存", "Save")}</button><button type="button" className="ghost" onClick={() => setEditing(null)}>{T("取消", "Cancel")}</button></div></form>
      : <div key={note.note_id} className="rule"><span>{note.text}<small>{note.author === "operator" ? T("你写的", "Written by you") : T(`${note.author_name ?? note.author} 记下的`, `Noted by ${note.author_name ?? note.author}`)}</small></span>
        <div className="acts"><button onClick={() => setEditing(note)}>{T("改", "Edit")}</button>
          <button disabled={busy} onClick={() => send(`${one(note)}/${name === "project" ? "promote" : "demote"}`, "POST", name === "project" ? undefined : { project_id: projectId })}>{name === "project" ? T("用到所有项目", "Use in every project") : T("只用在这个项目", "Only this project")}</button>
          <button disabled={busy} onClick={async () => { if (await sure({ title: T("删除这条？", "Delete this note?"), text: note.text, act: T("删除", "Delete"), danger: true })) send(one(note), "DELETE"); }}>{T("删除", "Delete")}</button></div></div>)}</>;
  return <>
    <h4>{T("规划者记住的事", "What the orchestrator remembers")}</h4>
    {error && <p className="err">{error}</p>}
    {layer("project", T("这个项目", "This project"))}{layer("service", T("所有项目", "Every project"))}
    <form className="inline" onSubmit={(e) => { e.preventDefault(); send(url, "POST", { scope, text }, () => setText("")); }}>
      <textarea rows={2} maxLength={data?.max_chars ?? 200} value={text} onChange={(e) => setText(e.target.value)} aria-label={T("让它记住", "Remember")} placeholder={T("让它记住一条，例如：提交说明用英文", "Something to remember, for example: write commit messages in English")} />
      {text.trim() && <div className="acts"><Select value={scope} onChange={(e) => setScope(e.target.value as "project" | "service")} aria-label={T("用在哪里", "Where")}><option value="project">{T("这个项目", "This project")}</option><option value="service">{T("所有项目", "Every project")}</option></Select>
        <button disabled={busy}>{T("记住", "Remember")}</button></div>}</form>
  </>;
}

/* ---------------- another computer ---------------- */

/** `tailnet`: what is known about Tailscale here, where it is known; `onTailscale` opens the part about it. */
export function AddComputer({ snap, known, tailnet, onTailscale }: { snap: Snapshot; known: number; tailnet: Tailnet | null; onTailscale: () => void }) {
  const [issued, setIssued] = useState<{ commands: { bash: string }; pairing_token: string; before: number } | null>(null);
  const { busy, act } = useAct();
  const copy = useCopy();
  const [plain, setPlain] = useState(false); // it could not be copied: shown with its token, to be copied by hand
  const local = snap.network_mode === "local";
  const on = tailnet !== null && stageOf(tailnet) === "ready";
  const easy = tailnet && (on || local) && <><p className="h">{on ? T(`在那台电脑上打开 BrainSwat 的「连接」，在 Tailscale 里点「${tailnet.tailscale.computer}」旁边的「加入」。`, `On that computer, open Connections in BrainSwat and press Join beside “${tailnet.tailscale.computer}” under Tailscale.`)
    : T("用 Tailscale 最省事：两台电脑登录同一个账号，点一下就能加入。", "Tailscale is the easiest way: sign in to the same account on both computers, then join with one click.")}</p>
    <div className="acts"><button onClick={onTailscale}>{on ? T("看 Tailscale", "See Tailscale") : T("用 Tailscale 连接", "Connect with Tailscale")}</button></div></>;
  const byCommand = (rest: ReactNode) => (easy ? <details open={issued !== null || undefined}><summary>{T("不用 Tailscale", "Without Tailscale")}</summary>{rest}</details> : rest);
  if (local) return <><h3>{T("加一台电脑", "Add a computer")}</h3>{easy}
    {byCommand(<LetIn says={T("要用命令加入，BrainSwat 得先接受局域网里的连接。", "To join with a command, BrainSwat has to accept connections from the local network first.")}
      application={T("Windows 应用不接受局域网里的连接，请用 Tailscale。", "The Windows application accepts no connections from the local network; use Tailscale.")} />)}</>;
  const joined = issued && known > issued.before;
  // The address this page was opened at is one the other computer can reach, unless it is this computer's own.
  const own = /^(localhost|127\.|\[::1\])/.test(location.hostname);
  return <><h3>{T("加一台电脑", "Add a computer")}</h3>{easy}
    {byCommand(joined ? <div className="st ok"><i /><span>{T("新电脑已经加入。", "The new computer has joined.")}</span></div> : !issued
      ? <><p className="h">{T("那台电脑要先装好 BrainSwat 和它要用的 Agent。", "Install BrainSwat and the agents it should use on that computer first.")}</p>
        <div className="acts"><button disabled={busy} onClick={() => void act(async () => {
          const made = await api<{ commands: { bash: string }; pairing_token: string }>("/api/live/nodes/pairing-tokens", "POST", { broker_url: own ? snap.broker_url : location.origin });
          setIssued({ ...made, before: known });
        })}>{T("生成加入命令", "Create the join command")}</button></div></>
      : <><p className="h">{T("在那台电脑上执行，10 分钟内有效，只能用一次：", "Run this on that computer. It works once, within 10 minutes:")}</p>
        <pre className="cmd">{plain ? issued.commands.bash : issued.commands.bash.replace(issued.pairing_token, "••••••")}</pre>
        <div className="acts"><button onClick={() => void copy(issued.commands.bash).then((ok) => setPlain(!ok))}>{T("复制", "Copy")}</button></div>
        <div className="st run"><i /><span>{T("等它连上来", "Waiting for it to connect")}</span></div></>)}</>;
}
