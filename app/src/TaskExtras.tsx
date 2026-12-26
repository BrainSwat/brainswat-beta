import { useState } from "react";
import type { Desk } from "./Actions";
import { api, q } from "./api";
import { PHONE } from "./frame";
import { T } from "./i18n";
import type { Attempt, InboxItem, Task, TaskDetail } from "./types";
import { useAct, useCopy, useSay } from "./ui";
import { sure } from "./controls";

const RESUMES = ["claude_code", "codex", "agy"]; // the CLIs that can go on with a session in a terminal

/** Open the session an attempt left behind, or show the command where this computer cannot open it. */
export function OpenSession({ attempt, taskId, desk }: { attempt: Attempt; taskId: string; desk: Desk }) {
  const [shown, setShown] = useState<{ command: string; reason: string } | null>(null);
  const { busy, act } = useAct();
  const say = useSay();
  const kind = desk.ws.snap.workers.find((w) => w.agent_id === attempt.agent_id)?.executor_type ?? "";
  if (!attempt.report?.session_id || !RESUMES.includes(kind)) return null;
  const open = () => void act(async () => {
    const done = await api<{ command: string; launched: boolean; reason: string }>("/api/live/sessions/terminal", "POST",
      { project_id: desk.projectId, task_id: taskId, attempt_no: attempt.attempt_no, launch: true });
    setShown(done.launched ? null : done);
    if (done.launched) say(T("已在终端打开", "Opened in a terminal"));
  });
  const copy = useCopy();
  return <div className="session"><div className="acts"><button disabled={busy} onClick={open}>{T("在终端打开", "Open in terminal")}</button></div>
    {shown && <><p className="h">{shown.reason}</p>
      <pre className="cmd">{shown.command}</pre><div className="acts"><button onClick={() => void copy(shown.command)}>{T("复制", "Copy")}</button></div></>}</div>;
}

/** What the operator can answer to a task that stopped because it may not do enough, before anyone else has. */
export function raiseItem(task: Task, projectId: string): InboxItem | undefined {
  const needs = task.permission?.needs;
  if (!needs || PHONE) return undefined;
  return { kind: "needs_decision", run_id: null, task_id: task.task_id, task_title: task.title, agent_id: task.target_agent, permission: task.permission,
    actions: [{ id: "retry", method: "POST", path: `/api/live/tasks/${q(task.task_id)}/retry`, body: { project_id: projectId, permission_level: needs.level } }] };
}

const ENDED = ["ACCEPTED", "CANCELLED", "DROPPED", "FAILED_EXHAUSTED"];

/** Whether an exploration's branch is there to delete, and the unfinished task that still needs it. */
export function explorationBranch(task: Task | undefined, tasks: Task[]): { usedBy?: Task } | null {
  if (!task?.explore || !task.worktree_branch || task.branch_deleted || !ENDED.includes(task.status)) return null;
  return { usedBy: tasks.find((t) => t.base_from_task === task.task_id && !ENDED.includes(t.status)) };
}

const tasksOf = (desk: Desk) => (desk.ws.snap.snapshot?.runs ?? []).flatMap((r) => r.tasks);
export const branchGone = (desk: Desk, taskId: string): boolean => Boolean(tasksOf(desk).find((t) => t.task_id === taskId)?.branch_deleted);

export function Exploration({ detail, desk }: { detail: TaskDetail; desk: Desk }) {
  const { busy, act } = useAct();
  const say = useSay();
  const id = detail.task.task_id;
  const tasks = tasksOf(desk);
  const task = tasks.find((t) => t.task_id === id);
  const branch = explorationBranch(task, tasks);
  if (!branch) return task?.explore && task.branch_deleted ? <p className="h">{T("这次探索的分支已删除。", "This exploration's branch was deleted.")}</p> : null;
  const remove = async () => {
    if (!(await sure({ title: T("删除这次探索的分支？", "Delete this exploration's branch?"), act: T("删除分支", "Delete the branch"), danger: true, text: T("它每一次尝试的代码都会删掉，不能再接着它做，完整改动以后也看不到。你的项目不受影响。",
      "The code of all its attempts goes: nothing can go on from it, and its full changes will no longer be shown. Your project is not affected.") }))) return;
    void act(async () => {
      const done = await api<{ failed: string[] }>(`/api/live/tasks/${q(id)}/exploration-branch/delete`, "POST", { project_id: desk.projectId });
      say(done.failed.length ? T(`有分支没删掉：${done.failed.join("、")}`, `Not deleted: ${done.failed.join(", ")}`) : T("分支已删除", "Branch deleted"));
      await desk.refresh();
    });
  };
  if (PHONE) return null;
  return <div className="acts"><button disabled={busy || Boolean(branch.usedBy)} onClick={remove}>{T("删除这次探索的分支", "Delete this exploration's branch")}</button>
    {branch.usedBy && <p className="h">{T(`「${branch.usedBy.title}」正接着它做，做完才能删。`, `“${branch.usedBy.title}” goes on from it; delete it after that ends.`)}</p>}</div>;
}
