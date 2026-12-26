import { useEffect, useState } from "react";
import { ItemActions, agentName, itemDetail, type Desk } from "./Actions";
import { decisionFor } from "./Child";
import { Num, Path } from "./FileName";
import { api, q } from "./api";
import { T } from "./i18n";
import { permissionStatus, ranText } from "./permissionText";
import type { TaskDetail, TaskDiff, TaskPermission, Undo } from "./types";
import { Exploration, OpenSession } from "./TaskExtras";
import { Again, Process, sessionAttempt } from "./TaskWork";
import { Dialog, Prose } from "./ui";
import { UndoPart } from "./Undo";
import { undoWord } from "./undoText";

export const STATUS: Record<string, [string, string]> = {
  AWAITING_APPROVAL: ["等你同意", "Waits for your OK"], BLOCKED_DEPS: ["等前面的任务", "Waits for earlier tasks"], QUEUED: ["排队中", "Queued"],
  LEASED: ["刚开始", "Starting"], RUNNING: ["进行中", "Running"], MERGE_VERIFYING: ["正在合入", "Merging"], IN_REVIEW: ["等审查", "In review"],
  NEEDS_DECISION: ["等决定", "Needs a decision"], MERGE_CONFLICT: ["合入冲突", "Merge conflict"], ACCEPTED: ["已完成", "Done"],
  FAILED_RETRYABLE: ["会再试", "Will retry"], FAILED_EXHAUSTED: ["没做成", "Failed"], CANCELLED: ["已取消", "Cancelled"], DROPPED: ["已放弃", "Dropped"],
};

/** Where a task stands, in words. */
export const standOf = (task: { status: string; permission?: TaskPermission; undo?: Undo }): string => permissionStatus(task) ?? undoWord(task) ?? T(...(STATUS[task.status] ?? [task.status, task.status]));

export function TaskDialog({ taskId, desk, tick, onClose }: { taskId: string; desk: Desk; tick: number; onClose: () => void }) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [diff, setDiff] = useState<TaskDiff | null>(null);
  const [noDiff, setNoDiff] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    api<TaskDetail>(`/api/live/tasks/${q(taskId)}`).then((d) => { setDetail(d); setError(""); }, (err: Error) => setError(err.message));
  }, [taskId, tick]);
  const status = detail?.task.status;
  const attempt = detail?.task.attempt_no;
  const reported = Boolean(detail?.attempts.some((a) => a.report));
  useEffect(() => {
    if (!reported) return;
    api<TaskDiff>(`/api/live/tasks/${q(taskId)}/diff?project_id=${q(desk.projectId)}`).then((d) => { setDiff(d); setNoDiff(""); }, (err: Error) => setNoDiff(err.message));
  }, [taskId, desk.projectId, status, attempt, reported]);

  const last = detail?.attempts.find((a) => a.report);
  const latest = last?.report;
  const session = detail ? sessionAttempt(detail) : undefined;
  const progress = detail?.task.progress;
  const { item: shown, mine, early } = decisionFor(taskId, detail, desk);
  return <>
    <Dialog title={detail?.task.title ?? T("任务", "Task")} onClose={onClose} wide>
      {error && <p className="err">{error}</p>}
      {!detail && !error && <p className="h">{T("正在读取…", "Loading…")}</p>}
      {detail && <>
        <p className="h">{standOf(detail.task)} · {agentName(desk, detail.task.target_agent)}{detail.task.attempt_no > 1 && T(` · 第 ${detail.task.attempt_no} 次`, ` · attempt ${detail.task.attempt_no}`)}</p>
        {shown && <div className={mine ? "ask" : "ask calm"}><p>{!mine && (early ? T("在等规划者审查，你也可以现在就决定。", "Waiting for the orchestrator's review; you can also decide now. ") : T("规划者会决定，你也可以现在就决定。\n", "The orchestrator decides about it; you can also decide now.\n"))}{itemDetail(shown, desk)}</p><ItemActions item={{ ...shown, actions: shown.actions.filter((a) => a.id !== "view_diff") }} desk={desk} primary={mine} /></div>}
        {detail.task.permission && <p className="h">{ranText(detail.task.permission)}</p>}
        {status === "RUNNING" && progress?.last_action && <p className="h now">{progress.last_action}</p>}
        {!shown && detail.task.escalation_reasons?.map((r) => <p className="h" key={r}>{r}</p>)}
        {latest?.summary && <><h3>{T("做了什么", "What was done")}</h3><Prose text={latest.summary} /></>}
        {latest?.details && <details><summary>{T("完整报告", "Full report")}</summary><Prose text={latest.details} /></details>}
        {!!latest?.verification_results?.length && <><h3>{T("验收", "Checks")}</h3>
          {latest.verification_results.map((r) => <details key={r.name} className="check"><summary><span className={`st ${r.skipped ? "" : r.passed ? "ok" : "wait"}`}><i /><span><code>{r.cmd || r.name}</code> {r.skipped ? T("没有运行", "not run") : r.passed ? T("通过", "passed") : T("没通过", "failed")}</span></span></summary>
            <pre>{r.output_tail || T("没有输出", "No output")}</pre></details>)}</>}
        {last?.verification_warnings?.map((w) => <p className="h" key={w}>{w}</p>)}
        {!shown && !!last?.scope_outside?.length && <p className="h">{T(`改了任务范围以外的文件：${last.scope_outside.join("、")}`, `Changed files outside the task's scope: ${last.scope_outside.join(", ")}`)}</p>}
        {diff && <><h3>{T(`改动，${diff.total_files} 个文件`, `Changes in ${diff.total_files} ${diff.total_files === 1 ? "file" : "files"}`)}</h3><ul className="names">{diff.files.map((f) => <li key={f.path}><Path path={f.path} /><Num add={f.additions} del={f.deletions} /></li>)}</ul>
          {diff.files.length > 0 && <div className="acts"><button onClick={() => { onClose(); desk.seeChanges(taskId); }}>{T("看改动", "See the changes")}</button></div>}</>}
        {noDiff && <p className="h">{noDiff}</p>}
        <details><summary>{T("任务要求", "What was asked")}</summary><Prose text={detail.task.spec.objective.summary} /></details>
        <Process detail={detail} desk={desk} />
        {session && <OpenSession key={session.attempt_no} attempt={session} taskId={taskId} desk={desk} />}
        <Exploration detail={detail} desk={desk} />
        <UndoPart key={`undo ${taskId}`} task={detail.task} desk={desk} tick={tick} />
        <Again key={taskId} detail={detail} desk={desk} onOpen={desk.openTask} />
      </>}
    </Dialog>
  </>;
}
