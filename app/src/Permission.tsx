// What an agent may do: the mark on its card, the choice in its settings, and the choice when it gets a task.
import { useEffect, useState, type ReactNode } from "react";
import type { Desk } from "./Actions";
import { api, q, useRead } from "./api";
import { Dial } from "./Dial";
import { T } from "./i18n";
import { edgeOf, link } from "./links";
import { LEVELS, above, acceptedLevels, levelAllows, levelHere, levelName, levelNote, usable, type Sending } from "./permissionText";
import type { AgentPermission, Entity, Level, Worker } from "./types";
import { Dialog, Icon, useAct, useSay } from "./ui";
import { Select, Opens } from "./controls";
import { editState } from "./workspace";

const DRAW: Record<Level, ReactNode> = {
  read: <><path d="M1.8 8S4.100 4.200 8 4.200 14.200 8 14.200 8 11.900 11.800 8 11.800 1.800 8 1.800 8z" /><circle cx="8" cy="8" r="1.7" /></>,
  edit: <path d="m3 13 .8-3.200 6.700-6.700a1.500 1.500 0 0 1 2.400 2.400L6.200 12.200zM9.300 4.300l2.400 2.400" />,
  edit_net: <><circle cx="8" cy="8" r="5.600" /><path d="M2.400 8h11.200M8 2.400c3.200 3.400 3.200 7.800 0 11.200M8 2.400c-3.200 3.400-3.200 7.800 0 11.200" /></>,
  full: <><rect x="3.200" y="7.200" width="9.600" height="6.300" rx="1.400" /><path d="M5.300 7.200V5a2.700 2.700 0 0 1 5.300-.7M8 9.800v1.300" /></>,
};
const Glyph = ({ level }: { level: Level }) => <svg viewBox="0 0 16 16" aria-hidden="true">{DRAW[level]}</svg>;

/** The most an agent may do, as one small mark. */
export function CeilingMark({ level }: { level: Level }) {
  const said = T(`最多「${levelName(level)}」：${levelAllows(level)}`, `At most “${levelName(level)}”: ${levelAllows(level)}`);
  return <span className={`level ${level}`} role="img" aria-label={said} title={said}><Glyph level={level} /></span>;
}

const projectOf = (desk: Desk) => desk.entities.find((e) => e.kind === "project" && e.project_id === desk.projectId);
const lineOf = (desk: Desk, agent: Entity) => { const project = projectOf(desk); return project && edgeOf(desk.ws.state, desk.projectId, agent.id, project.id)?.permission; };
/** What the agent's card shows: null while its computer reports nothing, or it has no line to the project. */
export const levelOnCard = (agent: Entity, worker: Worker | undefined, desk: Desk): Level | null => (worker?.ceiling ? levelHere(lineOf(desk, agent), worker.ceiling) : null);

/** The level one task has, in a line of text. */
export const LevelTag = ({ level }: { level: Level }) => <span className={`level tag ${level}`} title={levelAllows(level)}><Glyph level={level} />{levelName(level)}</span>;

const url = (agentId: string, projectId: string) => `/api/live/agents/${q(agentId)}/permission?project_id=${q(projectId)}`;
/** Sent when the settings changed what an agent may do: a box that is open beside them reads it again. */
const changed = new EventTarget();

function ReallyFull({ name, project, busy, onYes, onClose }: { name: string; project: string; busy: boolean; onYes: () => void; onClose: () => void }) {
  return <Dialog title={T(`对 ${name} 完全放开？`, `Remove all limits from ${name}?`)} onClose={onClose}>
    <p>{T("它运行的命令，和你自己在那台电脑上运行的一样：", "The commands it runs can then do what you can do on that computer:")}</p>
    <ul className="risks">
      <li>{T("能修改、删除任何文件，不只是这个项目的", "change or delete any file, not only this project's")}</li>
      <li>{T("能读到那里保存的登录信息和密钥，也能把内容发到网上", "read the logins and keys kept there, and send things over the network")}</li>
      <li>{T("规划者可以让它这样做任务，不再先问你", "the orchestrator may give it tasks at this level without asking you first")}</li></ul>
    <p className="h">{T(`只在「${project}」里放开，它在别的项目里不变。`, `This is for ${project} only; nothing changes for it in other projects.`)}</p>
    <p className="h">{T("只是某一个任务需要？不用改这里，把任务交给它时选「完全放开」就行。", "Only one task needs it? Leave this as it is and choose “No limits” when you hand over that task.")}</p>
    <div className="acts"><button type="button" autoFocus onClick={onClose}>{T("取消", "Cancel")}</button><button type="button" className="danger" disabled={busy} onClick={onYes}>{T("完全放开", "Remove all limits")}</button></div>
  </Dialog>;
}

/** The most this agent may do in this project, as a dial. The planner chooses for each task up to here; for more it has to ask.
 *  The lowest stop is its line to the project as well: with that the server refuses it any work on code. */
export function CeilingDial({ agent, desk }: { agent: Entity; desk: Desk }) {
  const id = agent.agent_id ?? agent.id;
  const project = projectOf(desk);
  const line = lineOf(desk, agent);
  const { data, error, read } = useRead<AgentPermission>(url(id, desk.projectId));
  const [asking, setAsking] = useState(false);
  const { busy, act } = useAct();
  const say = useSay();
  const save = (ceiling: Level) => act(async () => {
    const draw = async (permission: string) => { if (project && line !== permission && !(permission === "worktree-rw" && line === "read-write")) await editState((s) => link(s, desk.projectId, agent.id, project.id, permission)); };
    // Two writes: should the second fail, what stands is the stricter of the two, and the page shows it.
    try {
      if (ceiling === "read") await draw("read-only");
      await api(url(id, desk.projectId), "PUT", { ceiling, ...(ceiling === "full" ? { confirm: true } : {}) });
      if (ceiling !== "read") await draw("worktree-rw");
    } finally {
      changed.dispatchEvent(new Event("change"));
      await Promise.all([read(), desk.refresh()]);
    }
    setAsking(false);
    say(T("已保存，从下一个任务开始生效", "Saved; it applies from the next task"));
  });
  const takeBack = (level: Level) => void act(async () => {
    await api(url(id, desk.projectId), "PUT", { withdraw: level });
    changed.dispatchEvent(new Event("change"));
    await Promise.all([read(), desk.refresh()]);
    say(T(`已收回，下次用到「${levelName(level)}」时会再问你`, `Taken back. You are asked again when “${levelName(level)}” is needed`));
  });
  if (error) return <><p className="err" role="alert">{error}</p><div className="acts"><button type="button" onClick={() => void read()}>{T("再试一次", "Try again")}</button></div></>;
  if (!data) return <p className="h">{T("正在读取…", "Loading…")}</p>;
  const accepted = acceptedLevels(data);
  const now = levelHere(line, data.ceiling);
  const stops = LEVELS.map((level) => {
    const note = levelNote(data, level);
    return { value: level, name: levelName(level), warn: level === "full", ...(level !== now && !usable(data, level) ? { no: note } : { hint: <>{levelAllows(level)}{note && <small className="gap">{note}</small>}</> }) };
  });
  return <>
    {data.worker_outdated && <><div className="st wait"><i /><span>{T("它的电脑上 BrainSwat 太旧，这里的选择还管不到它。第一次派任务时会先问你。", "BrainSwat on its computer is too old to follow this. You will be asked before its first task.")}</span></div>
      <div className="acts"><button type="button" onClick={desk.openMachines}>{T("看电脑", "See computers")}</button></div></>}
    <Dial<Level | ""> label={T("权限", "Permission")} stops={stops} value={now ?? ""} onPick={(level) => (level === "full" ? setAsking(true) : level && save(level))}
      {...(now ? {} : { rest: { value: "" as const, name: T("还不能用这个项目", "No access to this project") } })} />
    <p className="h">{T("只管这个项目。", "For this project only. ")}{now === "read" ? T("要改代码的任务不会派给它。", "It gets no work that changes code.") : T("规划者在这个范围里给每个任务选，要更多会先问你。", "The orchestrator chooses for each task within this and asks you for more.")}</p>
    {accepted.length > 0 && <details className="given"><summary>{T(`你同意过 ${accepted.length} 项`, `You agreed to ${accepted.length}`)}</summary>
      <ul className="agreed">{accepted.map(({ level, text }) => <li key={level}><span><b>{levelName(level)}</b>{text}</span>
        <button type="button" disabled={busy} onClick={() => takeBack(level)} aria-label={T(`收回对「${levelName(level)}」的同意`, `Take back what you agreed to for “${levelName(level)}”`)}>{T("收回", "Take back")}</button></li>)}</ul></details>}
    {asking && <ReallyFull name={agent.name} project={project?.name ?? desk.projectId} busy={busy} onYes={() => void save("full")} onClose={() => setAsking(false)} />}</>;
}

/** What the agent that gets a task may do in this project; null until that is known. */
export function usePermission(agentId: string | null, desk: Desk): AgentPermission | null {
  const { projectId } = desk;
  const worker = desk.ws.snap.workers.find((w) => w.agent_id === agentId);
  const stamp = JSON.stringify([worker?.ceiling, worker?.permission_gaps, worker?.node_status]);
  const [got, setGot] = useState<{ id: string; permission: AgentPermission } | null>(null);
  useEffect(() => {
    if (!agentId) return;
    let here = true;
    const read = () => void api<AgentPermission>(url(agentId, projectId)).then((permission) => { if (here) setGot({ id: agentId, permission }); }, () => { if (here) setGot(null); });
    read();
    changed.addEventListener("change", read);
    return () => { here = false; changed.removeEventListener("change", read); };
  }, [agentId, projectId, stamp]);
  const agent = desk.entities.find((e) => e.kind === "agent" && (e.agent_id ?? e.id) === agentId);
  const looks = Boolean(agent && lineOf(desk, agent) === "read-only");
  return got && got.id === agentId ? (looks ? { ...got.permission, looks } : got.permission) : null;
}

/** Which permission one task gets. `auto` is what it gets without a choice. */
export function LevelChoice({ value, auto, permission, onPick, levels = LEVELS, chip }: {
  value: Level | null; auto: Level; permission: AgentPermission | null; onPick: (level: Level | null) => void; levels?: Level[]; chip?: boolean;
}) {
  const label = T("这个任务的权限", "Permission for this task");
  if (chip) return <Opens className={`chip level ${value ?? auto}`} label={label} title={levelName(value ?? auto)} face={<><Glyph level={value ?? auto} /><span>{value ? levelName(value) : T(`自动：${levelName(auto)}`, `Auto: ${levelName(auto)}`)}</span></>}>{(close) =>
    <Dial label={label} value={value ?? auto} onPick={(level) => { onPick(level === auto ? null : level); close(); }}
      stops={levels.map((level) => ({ value: level, name: levelName(level), warn: level === "full", ...(permission !== null && !usable(permission, level) ? { no: levelNote(permission, level) }
        : { hint: levelAllows(level) + (permission && above(level, permission.ceiling) ? T("超过它的上限，发送前会先让你同意。", " Above its limit: you agree to it before it is sent.") : "") }) }))} />}</Opens>;
  return <Select value={value ?? ""} aria-label={label} onChange={(e) => onPick((e.target.value || null) as Level | null)}>
    <option value="">{T(`自动：${levelName(auto)}`, `Auto: ${levelName(auto)}`)}</option>
    {levels.map((level) => <option key={level} value={level} disabled={permission !== null && !usable(permission, level)}>{levelName(level)}{permission && above(level, permission.ceiling) ? T("（超过上限）", " (above its limit)") : ""}</option>)}</Select>;
}

/** Said when Enter is pressed where going on agrees to something: that takes the button. */
export const agreeFirst = (): string => T("回车不会发送：先看输入框上面那句，再点「同意并发送」", "Enter does not send this: read the line above the box, then press “Agree and send”");

/** The button that sends what was typed. Where that agrees to something, another button with those words stands in its place.
 *  `why`: nothing can be sent here at all. The button says so when it is pointed at, which one that is `disabled` never does. */
export const SendButton = ({ agrees, disabled, title, why, onSend }: { agrees: boolean; disabled: boolean; title?: string; why?: string | null; onSend: () => void }) => why
  ? <button key="send" type="button" className="round send" aria-disabled="true" title={why} aria-label={T("发送", "Send")}><Icon name="up" /></button>
  : agrees ? <button key="agree" type="button" className="go you" disabled={disabled} onClick={onSend}>{T("同意并发送", "Agree and send")}</button>
  : <button key="send" type="button" className="round send" disabled={disabled} onClick={onSend} title={title} aria-label={T("发送", "Send")}><Icon name="up" /></button>;

/** What going on agrees to, above the button it is about. */
export const Agreement = ({ plan }: { plan: Sending }) => (plan.note ? <p className={`agree ${plan.agrees ? "asks" : ""}`} role="status"><Icon name="warn" /><span>{plan.note}</span></p> : null);
