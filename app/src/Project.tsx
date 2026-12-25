import { useEffect, useState } from "react";
import type { Desk } from "./Actions";
import { api, q, useRead } from "./api";
import { T } from "./i18n";
import { PlaceLines, SourceList } from "./Sources";
import type { Command, Project } from "./types";
import { editState } from "./workspace";
import { Dialog, Icon, useAct, useSay } from "./ui";
import { Select } from "./controls";

const HOURS = [1, 2, 4, 8, 12, 24, 48];
const MINUTES = [5, 10, 15, 30, 60, 120]; // the server takes up to 7200 seconds
const nearest = (list: number[], value: number) => (list.includes(value) ? list : [...list, value].sort((a, b) => a - b));

/**
 * A list of commands as lines: a line that stays the same keeps its name, folder and limits, also when the same command
 * is there twice for two folders. A line edited in place keeps its folder and limits.
 */
export function fromLines(text: string, old: Command[]): Command[] {
  const lines = text.split("\n").map((l) => l.trim()).filter(Boolean);
  const left: (Command | undefined)[] = [...old];
  const same = lines.map((cmd) => { const i = left.findIndex((c) => c?.cmd.trim() === cmd); return i < 0 ? undefined : left.splice(i, 1, undefined)[0]; });
  return lines.map((cmd, i) => same[i] ?? { ...(lines.length === old.length ? left[i] : undefined), required: true, name: cmd.slice(0, 60), cmd });
}

const LIMITS = [30, 60, 120, 300, 600, 900, 1200, 1800]; // seconds; the server takes 5 to 1800
const span = (sec: number) => (sec % 60 ? T(`${sec} 秒`, `${sec} seconds`) : T(`${sec / 60} 分钟`, `${sec / 60} ${sec === 60 ? "minute" : "minutes"}`));

/** Where the project's folder is, with a button that opens it where the server can do that. */
export function Folder({ projectId, shown }: { projectId: string; shown?: string }) {
  const url = `/api/live/projects/${q(projectId)}/folder`;
  const { data } = useRead<{ path: string | null; can_open: boolean }>(url);
  const { busy, act } = useAct();
  const say = useSay();
  return <>{data?.path ?? (data ? <PlaceLines projectId={projectId} shown={shown} /> : shown || "—")}{data?.can_open && <div className="acts"><button disabled={busy} onClick={() => void act(async () => {
    await api(`${url}/open`, "POST"); say(T("已在文件管理器里打开", "Opened in the file manager"));
  })}><Icon name="folder" />{T("打开文件夹", "Open the folder")}</button></div>}</>;
}

export function Lines({ title, hint, value, placeholder, onSave, first }: { title: string; hint: string; value: string; placeholder?: string; onSave: (text: string) => void; first?: boolean }) {
  const [text, setText] = useState(value);
  useEffect(() => setText(value), [value]);
  return <form onSubmit={(e) => { e.preventDefault(); onSave(text); }}><label className={first ? "lbl first" : "lbl"}>{title}
    <textarea className="mono" rows={2} value={text} placeholder={placeholder} onChange={(e) => setText(e.target.value)} /></label>
    <p className="h">{hint}</p>{text.trim() !== value && <div className="acts"><button>{T("保存", "Save")}</button></div>}</form>;
}

/** The settings most projects never touch. */
export function Advanced({ project, desk, save }: { project: Project; desk: Desk; save: (path: string, method: string, body: unknown) => Promise<unknown> }) {
  const url = `/api/live/projects/${q(project.project_id)}`;
  const { config } = project;
  const guard = config.guardrails ?? {};
  const cmds = (list: Command[] | undefined) => (list ?? []).map((c) => c.cmd).join("\n");
  const hours = (guard.max_run_duration_sec ?? 28800) / 3600;
  const minutes = (guard.default_task_timeout_sec ?? 900) / 60;
  const machines = desk.ws.nodes.length > 1 || config.closing_check_node_id;
  const put = (path: string, body: unknown) => void save(`${url}/${path}`, "PUT", body);
  const { busy, act } = useAct();
  const card = desk.ws.state.inventory.projects?.find((p) => p.project_id === project.project_id);
  const speak = (code: string) => void act(async () => {
    await editState((s) => { const p = s.inventory.projects!.find((x) => x.id === card!.id); if (p) p.task_language = code; });
    await desk.refresh();
  });
  const checks = config.default_verification_commands ?? [];
  return <><SourceList key={project.project_id} project={project} desk={desk} /><details><summary>{T("高级", "Advanced")}</summary>
    {checks.length > 0 && <><div className="lbl">{T("每条验收命令最多运行多久", "Longest each check command may run")}</div>
      {checks.map((c, i) => <label className="limit" key={i}><span><code>{c.cmd}</code>{c.cwd_relative && c.cwd_relative !== "." && <small>{T(`在 ${c.cwd_relative} 里运行`, `runs in ${c.cwd_relative}`)}</small>}</span>
        <Select value={c.timeout_sec ?? 300} onChange={(e) => put("default-verification", { commands: checks.map((x, n) => (n === i ? { ...x, timeout_sec: Number(e.target.value) } : x)) })}>
          {nearest(LIMITS, c.timeout_sec ?? 300).map((s) => <option key={s} value={s}>{span(s)}</option>)}</Select></label>)}
      <p className="h">{T("超过就算没通过。", "Past that it counts as failed.")}</p></>}
    <Lines title={T("开工前先准备环境", "Prepare the environment first")} placeholder="npm ci" value={cmds(config.prepare_commands)}
      hint={T("每个任务开始前在它自己的副本里运行，每行一条，例如装依赖。", "Run in each task's own copy before it starts, one per line; for example to install packages.")}
      onSave={(text) => put("prepare-commands", { commands: fromLines(text, config.prepare_commands ?? []) })} />
    <Lines title={T("交付前的完整检查", "Full check before delivery")} placeholder="npm run test:all" value={cmds(config.land_verification_commands)}
      hint={T("一批任务都做完后运行一遍，合入主分支前也运行。不填就用验收命令。", "Run once when a batch is done, and before anything goes into the main branch. Empty uses the check command.")}
      onSave={(text) => put("land-verification", { commands: fromLines(text, config.land_verification_commands ?? []) })} />
    {machines && <label className="lbl">{T("完整检查在哪台电脑上跑", "Computer for the full check")}
      <Select value={config.closing_check_node_id ?? ""} onChange={(e) => put("closing-check-node", { node_id: e.target.value || null })}>
        <option value="">{T("自动选", "Pick one automatically")}</option>{desk.ws.nodes.map((n) => <option key={n.node_id}>{n.node_id}</option>)}</Select></label>}
    <Lines title={T("要另一个 Agent 审查的文件", "Files another agent must review")} placeholder="payments/**" value={(config.cross_review?.paths ?? []).join("\n")}
      hint={T("改到这些文件的任务，要由另一个 Agent 审查通过才能合入。每行一个路径。", "A task that changes one of these needs a passing review by another agent before it is merged. One path per line.")}
      onSave={(text) => put("cross-review", { paths: text.split("\n").map((p) => p.trim()).filter(Boolean) })} />
    {card && <label className="lbl">{T("Agent 用什么语言写报告", "Language agents write their reports in")}<Select disabled={busy} value={card.task_language ?? ""} onChange={(e) => speak(e.target.value)}>
      <option value="">{T("不指定", "Not set")}</option><option value="zh-CN">中文</option><option value="en">English</option></Select></label>}
    <label className="lbl">{T("一批任务最多做多久", "Longest a batch may take")}<Select value={hours} onChange={(e) => put("run-duration-limit", { seconds: Number(e.target.value) * 3600 })}>
      {nearest(HOURS, hours).map((h) => <option key={h} value={h}>{T(`${h} 小时`, `${h} ${h === 1 ? "hour" : "hours"}`)}</option>)}</Select></label>
    <label className="lbl">{T("一个任务最多做多久", "Longest a task may take")}<Select value={minutes} onChange={(e) => put("default-task-timeout", { seconds: Number(e.target.value) * 60 })}>
      {nearest(MINUTES, minutes).map((m) => <option key={m} value={m}>{T(`${m} 分钟`, `${m} minutes`)}</option>)}</Select></label>
    <label className="lbl">{T("两批任务要改同一个文件时", "When two batches change the same files")}<Select value={config.scope_overlap_policy ?? "queue"} onChange={(e) => put("scope-overlap-policy", { policy: e.target.value })}>
      <option value="queue">{T("后来的排队等", "The later one waits")}</option><option value="reject">{T("不接受后来的", "The later one is refused")}</option></Select></label>
  </details></>;
}

const BLOCKED: Record<string, [string, string]> = {
  unfinished_runs: ["还有没做完的任务，先停掉它们", "It has unfinished work; stop that first"], active_leases: ["还有 Agent 在做它的任务", "An agent is still working on it"],
  checks_running: ["检查还在运行", "Its checks are still running"], node_operation_running: ["还有电脑在处理它的代码", "A computer is still handling its code"],
  pull_request_publishing: ["正在开 Pull Request", "A pull request is being opened"], brain_turn_running: ["规划者还在回复", "The orchestrator is still replying"],
  landing_running: ["正在合入主分支", "It is being merged into the main branch"], upstream_running: ["正在和远端仓库同步", "It is syncing with its remote repository"],
  delivery_open: ["有一次交付还没结束，先做完或取消它", "A delivery is not over yet; finish or cancel it first"], delivery_running: ["交付正在停下", "A delivery is still stopping"],
};

function Delete({ project, onClose, onDone }: { project: Project; onClose: () => void; onDone: () => Promise<void> }) {
  const url = `/api/live/projects/${q(project.project_id)}`;
  const { data, error } = useRead<{ blockers: { code: string; message: string }[]; can_delete: boolean; counts: Record<string, number>; canvases: unknown[] }>(`${url}/deletion`);
  const [typed, setTyped] = useState("");
  const { busy, act } = useAct();
  const say = useSay();
  return <Dialog title={T(`删除 ${project.name}`, `Delete ${project.name}`)} onClose={onClose}>
    {error && <p className="err">{error}</p>}
    {data && <><p>{T(`会永久删除 BrainSwat 里的 ${data.counts.tasks} 个任务、${data.counts.conversations} 个对话，和还没交付的改动。`, `This permanently deletes its ${data.counts.tasks} tasks and ${data.counts.conversations} conversations in BrainSwat, and any changes not delivered yet.`)}</p>
      <p className="h">{T("你自己的项目文件夹和远端仓库不会动。", "Your own project folder and the remote repository are not touched.")}</p>
      {data.blockers.map((b) => <div key={b.code} className="st wait"><i /><span>{BLOCKED[b.code] ? T(...BLOCKED[b.code]!) : b.message}</span></div>)}
      {data.can_delete && <form onSubmit={(e) => { e.preventDefault(); void act(async () => {
        await api(`${url}/delete`, "POST", { project_id: project.project_id });
        await onDone(); onClose(); say(T("已删除", "Deleted"));
      }); }}><label>{T(`输入 ${project.project_id} 确认`, `Type ${project.project_id} to confirm`)}<input autoFocus value={typed} onChange={(e) => setTyped(e.target.value)} /></label>
        <div className="acts"><button disabled={busy || typed.trim() !== project.project_id}>{T("永久删除", "Delete for good")}</button><button type="button" className="ghost" onClick={onClose}>{T("取消", "Cancel")}</button></div></form>}</>}
  </Dialog>;
}

export function PutAway({ project, desk }: { project: Project; desk: Desk }) {
  const { busy, act } = useAct();
  const say = useSay();
  return <><h4>{T("不再用这个项目", "Done with this project")}</h4>
    <p className="h">{T("归档后从列表里消失，内容都留着，随时可以放回来。归档之后才能删除。", "Archiving takes it off the list and keeps everything; you can bring it back. It can be deleted once it is archived.")}</p>
    <div className="acts"><button disabled={busy} onClick={() => void act(async () => {
      await api(`/api/live/projects/${q(project.project_id)}/archive`, "POST", { archived: true });
      await desk.refresh(); say(T("已归档，在项目菜单底部能找到", "Archived; find it at the bottom of the project menu"));
    })}>{T("归档项目", "Archive project")}</button></div></>;
}

export function Archived({ projects, refresh, onClose, onBack }: { projects: Project[]; refresh: () => Promise<void>; onClose: () => void; onBack: (id: string) => void }) {
  const [doomed, setDoomed] = useState<Project | null>(null);
  const { busy, act } = useAct();
  if (doomed) return <Delete project={doomed} onClose={() => setDoomed(null)} onDone={refresh} />;
  return <Dialog title={T("已归档的项目", "Archived projects")} onClose={onClose}>
    {!projects.length && <p className="h">{T("没有归档的项目。", "No archived projects.")}</p>}
    {projects.map((p) => <div className="t tool" key={p.project_id}><div>{p.name}{p.name !== p.project_id && <small>{p.project_id}</small>}</div>
      <button disabled={busy} onClick={() => void act(async () => {
        await api(`/api/live/projects/${q(p.project_id)}/archive`, "POST", { archived: false }); await refresh(); onBack(p.project_id);
      })}>{T("放回来", "Bring back")}</button><button onClick={() => setDoomed(p)}>{T("删除…", "Delete…")}</button></div>)}
  </Dialog>;
}
