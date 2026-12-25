import { useState } from "react";
import { api, q } from "./api";
import { T } from "./i18n";
import type { Project, Team } from "./types";
import { Dialog, useAct } from "./ui";
import { Select } from "./controls";

/** Instead of the automatic team: the team and the way of working of another project. */
export function CopyTeam({ projectId, teams, waiting, onCopied }: { projectId: string; teams: Project[]; waiting: boolean; onCopied: (team: Team) => void }) {
  const [from, setFrom] = useState(teams[0]!.project_id);
  const [error, setError] = useState("");
  const { busy, act } = useAct();
  return <form className="offer" onSubmit={(e) => { e.preventDefault(); void act(async () => {
    setError("");
    try { onCopied(await api<Team>(`/api/live/projects/${q(projectId)}/team/copy`, "POST", { from_project_id: from })); } catch (err) { setError((err as Error).message); }
  }); }}>
    <b>{T("或者照搬另一个项目的团队", "Or take over another project's team")}</b>
    <p className="h">{T("同样的 Agent、分工、说明和工作方式。那个项目不会变。", "The same agents, roles, instructions and way of working. That project stays as it is.")}</p>
    <div className="acts"><Select value={from} onChange={(e) => setFrom(e.target.value)} aria-label={T("照搬哪个项目", "Which project")}>{teams.map((p) => <option key={p.project_id} value={p.project_id}>{p.name}</option>)}</Select>
      <button disabled={busy || waiting}>{busy ? T("正在照搬…", "Taking it over…") : T("照搬", "Take it over")}</button></div>
    {error && <p className="err" role="alert">{error}</p>}
  </form>;
}

/** Which check commands were found in the project's own files; one of several places can have one for each. */
export function TeamChecks({ team }: { team: Team }) {
  return (team.source_checks?.length ?? 0) > 1 ? <><p className="h">{T("验收命令取自每个地方自己的文件：", "Each place's own files name its check command:")}</p>
      <ul className="lines">{team.source_checks!.map((c) => <li key={c.folder}><b>{c.folder}</b><code>{c.command.cmd}</code></li>)}</ul></>
      : <p className="h">{team.verification ? T(`验收命令取自这个项目的 ${team.verification.source}：`, `The check command comes from this project's ${team.verification.source}: `) : T("这个项目自己的命令可以在它的卡片里设置。", "Set this project's own commands on its card.")}{team.verification && <code>{team.verification.command.cmd}</code>}</p>;
}

export function CopiedTeam({ team, from, onClose }: { team: Team; from: string; onClose: () => void }) {
  const { envs = [], missing = [] } = team.copied ?? {};
  const list = (names: string[]) => names.join(T("、", ", "));
  return <Dialog title={T("团队已就位", "The team is in place")} onClose={onClose}>
    <p>{T(`照搬了「${from}」的团队和工作方式。两个项目共用这些 Agent 和它们的额度。`, `Taken over from “${from}”, with its way of working. Both projects share these agents and their quota.`)}</p>
    {(team.members ?? []).map((m) => <div key={m.agent_id} className="st ok"><i /><span>{m.name}{m.agent_id === team.planner_id && T("，规划", ", plans")}</span></div>)}
    {envs.length > 0 && <p className="h">{T(`能运行命令的地方：${list(envs)}`, `Places to run commands: ${list(envs)}`)}</p>}
    {missing.length > 0 && <div className="st wait"><i /><span>{T(`已经不在了，没有带过来：${list(missing)}`, `No longer there, so left out: ${list(missing)}`)}</span></div>}
    {!team.planner_id && <div className="st wait"><i /><span>{T("这里没有能用的规划者。打开一个 Agent 的设置，让它来规划。", "No agent here can plan yet. Open an agent's settings and let it plan.")}</span></div>}
    <h3>{T("没有照搬的", "Not taken over")}</h3>
    <p className="h">{T("准备环境、验收和交付前检查的命令，受保护的文件，要另一个 Agent 审查的文件，完整检查用的电脑，定时任务，规划者记住的事，代码来源。", "The commands that prepare, check and deliver, protected files, files another agent must review, the computer for the full check, scheduled work, what the orchestrator remembers, and where the code comes from.")}</p>
    <TeamChecks team={team} />
    <div className="acts"><button className="pri" onClick={onClose}>{T("开始", "Start")}</button></div>
  </Dialog>;
}
