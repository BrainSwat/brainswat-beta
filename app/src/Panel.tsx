import { whyMe, withSendBack } from "./Child";
import { DeliveredHow } from "./Sources";
import { useEffect, useState } from "react";
import { Automation, Sync } from "./More";
import { ItemActions, itemDetail, type Desk } from "./Actions";
import { AgentMark, spentText } from "./Agent";
import { TOP_UP, money, paysByUse, readAt, toneOf, topUp } from "./balance";
import { AgentAdvanced, ReadAgain } from "./AgentMore";
import { Choice } from "./Dial";
import { Switch } from "./controls";
import { CeilingDial } from "./Permission";
import { State } from "./State";
import { EFFORTS_OF, ModelBox, Plans, configOf } from "./Knobs";
import { Advanced, Folder, Lines, PutAway, fromLines } from "./Project";
import { useReadings, type Readings } from "./readings";
import { EnvSettings, EnvStatus, Place } from "./Team";
import { standOf } from "./TaskDialog";
import { AgentSignIn } from "./AgentSignIn";
import { api, q } from "./api";
import { PHONE, SHELL } from "./frame";
import { T, clock } from "./i18n";
import { cliOfAgent, signInNeed } from "./signIn";
import { asksBack, inboxKey, openRuns } from "./flow";
import { windowName, agentCard, elsewhere, headline, leftOf, plansNow, projectCard, tokensUsed, outOfQuota } from "./model";
import type { Balance, Brain, Entity, Project, QuotaPolicy, Task, Worker } from "./types";
import { Icon, useAct, useSay } from "./ui";
import { isBuddy, troubleNow } from "./workbuddy";

const Radio = ({ name, value, now, label, hint, onPick }: {
  name: string; value: string; now: string; label: string; hint: string; onPick: (value: string) => void;
}) => (
  <label className="o"><input type="radio" name={name} checked={value === now} onChange={() => onPick(value)} /><span>{label}<small>{hint}</small></span></label>
);

function useSave(desk: Desk) {
  const { busy, act } = useAct();
  const say = useSay();
  return { busy, save: (path: string, method: string, body: unknown) => act(async () => {
    await api(path, method, body);
    await desk.refresh();
    say(T("已保存", "Saved"));
  }) };
}

const TaskRows = ({ tasks, desk }: { tasks: Task[]; desk: Desk }) => (
  <>{tasks.map((t) => <div className="t" key={t.task_id}><button className="link" onClick={() => desk.openTask(t.task_id)}>{t.title}</button><span>{standOf(t)}</span></div>)}</>
);

function BalanceText({ balance }: { balance?: Balance }) {
  if (!balance) return <p className="h">{T("还没有读到余额。它用的不是 DeepSeek 自己的服务时，这里没有余额。", "No balance reading yet. There is none when it does not use DeepSeek's own service.")}</p>;
  const tone = toneOf(balance);
  return <>
    <div className={`amounts ${tone}`}>{balance.amounts.length ? balance.amounts.map((one) => <b key={one.currency}>{money(one)}</b>) : <b>0</b>}</div>
    <p className="h">{readAt(balance)}{T("。", ". ")}{tone === "stale" ? T("之后没有读到新的，现在可能不一样了。", "Nothing newer was read since, so it may differ by now.")
      : balance.state === "empty" ? <>{T("余额用完了，它不接新任务。", "Nothing is left, so it takes no new tasks. ")}{topUp()}</>
        : balance.state === "low" ? T("余额不多了，用完后它会停下来等充值。", "Little is left. When it is used up, the agent stops and waits for a top-up.") : ""}</p>
    {balance.state !== "ok" && <p className="h"><a href={TOP_UP} target="_blank" rel="noreferrer">{T("去 DeepSeek 充值", "Top up at DeepSeek")}</a></p>}
  </>;
}

const TOGETHER = [1, 2, 3, 4];

/** Everything about an agent on one page: what is left, what it may do, how it thinks, who checks it, where it belongs. */
function AgentSheet({ entity, worker, brain, desk, readings, onGone }: { entity: Entity; worker?: Worker; brain?: Brain; desk: Desk; readings: Readings; onGone: () => void }) {
  const { busy, save } = useSave(desk);
  const runs = desk.ws.snap.snapshot?.runs ?? [];
  const id = entity.agent_id ?? entity.id;
  const card = agentCard(entity, worker, brain, runs, desk.ws.inbox, desk.ws.nodes, desk.projectId);
  const recent = runs.flatMap((r) => r.tasks).filter((t) => t.target_agent === id && t.status === "ACCEPTED").sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 5);
  const windows = worker?.account?.windows ?? [];
  const tokens = tokensUsed(runs, id, entity.brain_id);
  const { node, config } = configOf(id, worker, desk);
  const need = signInNeed(worker, desk.ws.nodes, card.items);
  const trouble = troubleNow(worker);
  const why = trouble ? !(trouble.signIn && need) && trouble.text : worker?.health !== "READY" && worker?.health_detail;
  const told = card.lines.filter((line) => line.tone !== "ok"); // that it is ready needs no line
  const canPlan = Boolean(brain) || !worker || worker.executor_type in EFFORTS_OF || Boolean(elsewhere(node?.node_id, desk.ws.nodes));
  const change = (patch: Record<string, unknown>) => save(`/api/live/nodes/${q(node!.node_id)}/executors`, "POST", { ...config, ...patch });
  const approve = brain?.allow_self_approve ? "auto" : brain?.self_approve_after_review ? "peer" : "you";
  const now = config?.max_concurrency ?? 1;
  return <>
    {(told.length > 0 || card.items.length > 0 || need || why) && <><h4>{T("现在", "Now")}</h4>
      {told.map((line, i) => <div key={i} className={`st ${line.tone}`}><i /><span>{line.text}</span></div>)}
      {card.items.map((item) => <div key={inboxKey(item)} className="ask"><b><State is="you" />{headline(item)}</b><p>{[whyMe(item), itemDetail(item, desk)].filter(Boolean).join(T("", " "))}</p><ItemActions item={item.planner_away ? withSendBack(item, desk.projectId) : item} desk={desk} /></div>)}
      {!PHONE && brain && outOfQuota(brain) && <p className="h">{T("额度提前恢复或刚充过值，读到后会自己继续。也可以", "If its quota came back early or you bought more, it goes on by itself once that is read. Or ")}<button type="button" className="link" onClick={() => void save(`/api/live/brains/${q(brain.brain_id)}/wake`, "POST", {})}>{T("现在就试", "try now")}</button></p>}
      {need && <AgentSignIn cli={need.cli} node={need.node} refused={need.refused} refresh={desk.refresh} />}
      {why && <p className="h">{why}</p>}</>}
    {worker && paysByUse(worker) ? <>{isBuddy(worker) ? <h4>{T("用量", "Usage")}</h4> : <ReadAgain what="account" label={T("重新读余额", "Read the balance again")} readings={readings}>{T("余额", "Balance")}</ReadAgain>}
      {!isBuddy(worker) && <BalanceText balance={worker.account?.balance} />}
      <p className="h">{tokens ? spentText(tokens) + T("。", ". ") : T("在这个项目里还没有用量。", "Nothing used in this project yet. ")}{isBuddy(worker) ? T("它不报告还剩多少 credits，在 WorkBuddy 的网站上看。", "It does not report how many credits are left; WorkBuddy's website does.") : ""}</p></> : <>
      <ReadAgain what="account" label={T("重新读额度", "Read the quota again")} readings={readings}>{T("额度", "Quota")}</ReadAgain>
      {config?.account_label ? <p className="h">{T(`账号：${String(config.account_label)}`, `Account: ${String(config.account_label)}`)}</p> : null}
      {windows.length ? windows.map((w) => { const left = leftOf(w); return <div key={`${w.group ?? ""}${w.name}`} className="quota"><span>{windowName(w.name)}</span>
        <div className="meter">{left !== null && <span className={left < 20 ? "low" : ""} style={{ width: `${left}%` }} />}</div><small>{left === null ? "—" : `${Math.round(left)}%`}</small>
        {w.resets_at && <p className="h">{T(`${clock(w.resets_at)} 重置`, `Resets ${clock(w.resets_at)}`)}</p>}</div>; }) : <p className="h">{T("还没有读到额度。", "No quota reading yet.")}</p>}
      {worker?.executor_type === "claude_code" && <p className="h">{T("Claude Code 只在做任务时报告额度。", "Claude Code reports its quota only while it works on a task.")}</p>}</>}
    {node && cliOfAgent(config) === "opencode" && <><h4>{T("账号", "Account")}</h4><p className="h">{T("免费模型不用登录。登录后可以用自己账号里的模型。", "Its free models need no sign-in. Signed in, it can use the models of your own account.")}</p>
      <AgentSignIn cli="opencode" node={node} refresh={desk.refresh} /></>}
    {PHONE ? <>{recent.length > 0 && <><h4>{T("最近做完", "Recently finished")}</h4><TaskRows tasks={recent} desk={desk} /></>}<p className="h">{T("它的设置要在电脑上改。", "Its settings are changed on the computer.")}</p></> : <fieldset aria-busy={busy}>
      <h4>{T("能做什么", "What it does")}</h4>
      {worker?.ceiling && <CeilingDial agent={entity} desk={desk} />}
      {canPlan && <Plans entity={entity} desk={desk} />}
      {config && <Choice label={T("同时做几个任务", "Tasks at the same time")} value={String(now)} onPick={(n) => change({ max_concurrency: Number(n) })}
        stops={[...new Set([...TOGETHER, now])].sort((a, b) => a - b).map((n) => ({ value: String(n), name: String(n), hint: n === 1 ? T("一个做完再做下一个，最稳。", "One after the other; the steadiest.") : T(`最多 ${n} 个一起做。更快，也更快用完额度。`, `Up to ${n} at once. Faster, and uses its quota faster.`) }))} />}
      <h4>{T("模型", "Model")}</h4>
      <ModelBox entity={entity} worker={worker} desk={desk} />
      {brain && <Switch label={T("简单任务调低强度", "Less effort for simple tasks")} hint={T("省额度。不会高过每个 Agent 自己的设置", "Saves quota. Never above each agent's own setting")} on={Boolean(brain.allow_effort_choice)}
        onPick={(on) => void save(`/api/live/brains/${q(brain.brain_id)}`, "PATCH", { allow_effort_choice: on })} />}
      {brain && <><h4>{T("审查", "Review")}</h4><Choice label={T("它自己做的活，谁批准", "Who approves its own work")} value={approve}
        onPick={(v) => save(`/api/live/brains/${q(brain.brain_id)}`, "PATCH", { allow_self_approve: v === "auto", self_approve_after_review: v === "peer" })}
        stops={[{ value: "you", name: T("我来批准", "I do"), hint: T("验收通过后，等你点一下才合入。", "After the checks pass it waits for your click.") },
          { value: "peer", name: T("另一个 Agent 审查", "Another agent"), hint: T("别的 Agent 审查通过就合入。多用一份额度，不用等你。", "Merged once another agent's review passes. Uses that agent's quota instead of your time.") },
          { value: "auto", name: T("它自己批准", "It does"), warn: true, hint: T("验收通过后由它自己审查并合入。改到任务范围以外时仍会问你。", "It reviews and merges by itself after the checks pass. Changes outside the task still come to you.") }]} /></>}
      <Place key={entity.id} agent={entity} desk={desk} onGone={onGone} />
      {recent.length > 0 && <><h4>{T("最近做完", "Recently finished")}</h4><TaskRows tasks={recent} desk={desk} /></>}
      <AgentAdvanced key={`more ${entity.id}`} agent={entity} desk={desk} label={config?.account_label as string | undefined} onLabel={config && ((label) => void change({ account_label: label }))} />
    </fieldset>}</>;
}

function QuotaChoice({ project, desk }: { project: Project; desk: Desk }) {
  const { save } = useSave(desk);
  const now: QuotaPolicy = project.config.quota_policy ?? "ask";
  return <><h4>{T("额度用完时", "When quota runs out")}</h4>
    {([["ask", T("问我", "Ask me"), T("你没回复就等到重置，再自动继续", "Without an answer it goes on by itself after the reset")],
      ["move", T("改派给空闲的 Agent", "Give the task to a free agent"), T("要等半小时以上才换人，从已保存的提交接着做", "When the wait is over half an hour; it continues from the saved commit")],
      ["wait", T("一直等到重置", "Wait for the reset"), T("不换人，也不提醒", "Nobody else takes it and you are not asked")]] as const)
      .map(([value, label, hint]) => <Radio key={value} name="quota" value={value} now={now} label={label} hint={hint}
        onPick={(v) => void save(`/api/live/projects/${q(project.project_id)}/quota-policy`, "PUT", { policy: v })} />)}
    <p className="h">{T("对这个项目的整个团队生效。", "Applies to this project's whole team.")}</p></>;
}

function ProjectStatus({ entity, project, desk, delivery }: { entity: Entity; project?: Project; desk: Desk; delivery: React.ReactNode }) {
  const runs = desk.ws.snap.snapshot?.runs ?? [];
  const card = projectCard(project, runs, entity, desk.ws.inbox, openRuns(runs).some((run) => asksBack(run, desk.ws.brains)));
  return <>
    <h4>{T("现在", "Now")}</h4>
    {card.lines.map((line, i) => <div key={i} className={`st ${line.tone}`}><i /><span>{line.text}</span></div>)}
    {card.items.map((item) => <div key={item.kind + item.run_id} className="ask"><b>{headline(item)}</b><p>{[whyMe(item), itemDetail(item, desk)].filter(Boolean).join(T("", " "))}</p><ItemActions item={item.planner_away ? withSendBack(item, desk.projectId) : item} desk={desk} /></div>)}
    {delivery}
    {project && !PHONE && <Sync project={project} desk={desk} />}
    {runs.slice(0, 4).map((run) => <div key={run.run_id}><h4>{run.title}</h4>{run.tasks.length ? <TaskRows tasks={run.tasks} desk={desk} /> : <p className="h">{T("还没有任务。", "No tasks yet.")}</p>}</div>)}
    <h4>{T("代码", "Code")}</h4>
    <dl>{!PHONE && <><dt>{T("位置", "Where")}</dt><dd><Folder projectId={desk.projectId} shown={entity.path} /></dd></>}<dt>{T("交付", "Delivery")}</dt><dd><DeliveredHow projectId={desk.projectId} /></dd></dl>
    <div className="acts"><button onClick={desk.browse}>{T("看文件", "Browse files")}</button></div>
  </>;
}

function ProjectSettings({ project, desk }: { project: Project; desk: Desk }) {
  const { busy, save } = useSave(desk);
  const commands = project.config.default_verification_commands ?? [];
  const paths = (project.config.guardrails?.protected_paths ?? []).join("\n");
  const [guard, setGuard] = useState(paths);
  useEffect(() => { setGuard(paths); }, [paths]);
  const url = `/api/live/projects/${q(project.project_id)}`;
  return <fieldset disabled={busy}>
    <Lines first title={T("验收命令", "Check commands")} placeholder="npm test" value={commands.map((c) => c.cmd).join("\n")}
      hint={T("每行一条。每个任务都要全部通过才算完成。", "One per line. Every task has to pass them all to count as done.")}
      onSave={(text) => void save(`${url}/default-verification`, "PUT", { commands: fromLines(text, commands) })} />
    <form onSubmit={(e) => { e.preventDefault(); void save(`${url}/protected-paths`, "PUT", { paths: guard.split("\n").map((p) => p.trim()).filter(Boolean) }); }}>
      <h4><label htmlFor="guard">{T("不许 Agent 改的文件", "Files agents may not change")}</label></h4>
      <textarea id="guard" className="mono" rows={3} value={guard} onChange={(e) => setGuard(e.target.value)} placeholder="migrations/**" />
      <p className="h">{T("每行一个路径。", "One path per line.")}</p>
      {guard.trim() !== paths && <div className="acts"><button>{T("保存", "Save")}</button></div>}
    </form>
    <QuotaChoice project={project} desk={desk} />
    <Automation projectId={project.project_id} />
    <h4>{T("规划者记住的事", "What the orchestrator remembers")}</h4>
    <div className="acts"><button type="button" onClick={desk.openMemory}>{T("打开记忆", "Open memory")}</button></div>
    <Advanced project={project} desk={desk} save={save} />
    <PutAway project={project} desk={desk} />
  </fieldset>;
}

export function Panel({ entity, desk, onClose, delivery }: { entity: Entity | null; desk: Desk; onClose: () => void; delivery: React.ReactNode }) {
  const [tab, setTab] = useState<"status" | "settings">("status");
  const [shown, setShown] = useState<Entity | null>(entity); // stays drawn while the panel slides out
  useEffect(() => { if (entity) setShown(entity); }, [entity]);
  const e = entity ?? shown;
  const agent = e?.kind === "agent" ? e : null;
  const worker = agent ? desk.ws.snap.workers.find((w) => w.agent_id === (agent.agent_id ?? agent.id)) : undefined;
  const brain = agent && plansNow(agent, desk.ws.brains) ? desk.ws.brains.find((b) => b.brain_id === agent.brain_id) : undefined;
  const project = desk.ws.snap.projects.find((p) => p.project_id === desk.projectId);
  const readings = useReadings(worker, entity?.kind === "agent", desk);
  return (
    <section id="info" className={entity ? "" : "shut"} inert={!entity} aria-label={T("卡片详情", "Card details")}>
      {e && <>
        <div className="head">{agent ? <AgentMark entity={agent} worker={worker} /> : <span className="mark place"><Icon name={e.kind === "project" ? "folder" : "machine"} /></span>}
          <h2>{e.name}<small>{e.kind === "project" ? T("项目", "Project") : agent ? [worker?.node_id, worker ? worker.node_status === "ONLINE" ? T("在线", "online") : T("离线", "offline") : T("没有电脑报告它", "no computer reports it")].filter(Boolean).join(" · ") : T("环境", "Environment")}</small></h2></div>
        <button type="button" className="ghost only x" onClick={onClose} aria-label={T("关闭", "Close")}><Icon name={SHELL === "windows" ? "left" : "close"} /></button>{/* beside the cross of the window, a second one would be taken for it */}
        {!agent && !PHONE && <div className="tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === "status"} onClick={() => setTab("status")}>{T("状态", "Status")}</button>
          <button type="button" role="tab" aria-selected={tab === "settings"} onClick={() => setTab("settings")}>{T("设置", "Settings")}</button></div>}
        <div id="body" role={agent ? undefined : "tabpanel"} key={e.id + (agent ? "" : tab)}>
          {agent && <AgentSheet entity={agent} worker={worker} brain={brain} desk={desk} readings={readings} onGone={onClose} />}
          {e.kind === "project" && project && (tab === "status" ? <ProjectStatus entity={e} project={project} desk={desk} delivery={delivery} />
            : <ProjectSettings project={project} desk={desk} />)}
          {e.kind === "env" && (tab === "status" ? <EnvStatus env={e} desk={desk} /> : <EnvSettings env={e} desk={desk} onGone={onClose} />)}
        </div></>}
    </section>
  );
}
