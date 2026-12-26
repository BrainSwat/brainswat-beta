// Undoing an accepted task: where that stands and what is said about it. No React and no requests here.
import { isUndone } from "./flow";
import { T } from "./i18n";
import type { Undo, UndoPlan } from "./types";

/** Whether the line of a merged task offers it: nothing stands about an undo yet, and it took no other task's change out. */
export const canUndo = (task: { task_id: string; undo?: Undo }): boolean => !task.undo && !task.task_id.startsWith("undo-");
export const undoRuns = (undo?: Undo): boolean => ["VERIFYING", "READY"].includes(undo?.status ?? "");
export const undoFailed = (undo: Undo): boolean => ["CONFLICT", "FAILED", "ERROR"].includes(undo.status);
/** An agent was given the change to take out, and is not done with it. */
export const undoIsGiven = (undo?: Undo): boolean => Boolean(undo?.helper && undo.status !== "DONE" && !["ACCEPTED", "CANCELLED", "DROPPED", "FAILED_EXHAUSTED"].includes(undo.helper.status));

/** In a few words, in place of where the task stands; null when there is nothing about it to say there. */
export function undoWord(task: { status: string; undo?: Undo }): string | null {
  const { undo } = task;
  if (undoRuns(undo)) return undo!.action === "UNDO" ? T("正在撤销", "Being undone") : T("正在放回来", "Being put back");
  if (isUndone(task)) return T("已撤销", "Undone");
  if (undoIsGiven(undo)) return T("正在让 Agent 去掉", "An agent takes it out");
  return undo ? T("已合入，没撤成", "Merged, not undone") : null;
}

/** How the last undo stands, in a sentence or two. */
export function undoSays(undo: Undo): string {
  const back = undo.action === "RESTORE";
  if (undoRuns(undo)) return back ? T("正在跑检查，通过后它的改动就回来了。", "The checks are running. Its change comes back once they pass.")
    : T("正在跑检查，通过后它的改动就会去掉。", "The checks are running. Its change is taken out once they pass.");
  if (undo.status === "CONFLICT") {
    const files = undo.files.join(T("、", ", "));
    return back ? T(`后来的改动碰到了同样的地方（${files}），没法直接放回来。什么都没变。`, `Later work changed the same places (${files}), so it cannot simply be put back. Nothing was changed.`)
      : T(`后来的改动碰到了同样的地方（${files}），没法直接去掉。什么都没变。`, `Later work changed the same places (${files}), so it cannot simply be taken out. Nothing was changed.`);
  }
  if (undo.status === "FAILED") {
    const names = undo.failed_checks.map((check) => check.name).join(T("、", ", "));
    return back ? T(`放回来以后检查没通过：${names}。所以什么都没变。`, `With it back, the checks fail: ${names}. So nothing was changed.`)
      : T(`去掉它以后检查没通过：${names}。所以什么都没变。`, `Without it, the checks fail: ${names}. So nothing was changed.`);
  }
  if (undo.status === "DONE") return T("它的改动已经从项目里去掉，别的任务的改动都在。", "Its change is out of the project. The other tasks' changes are all there.");
  return undo.reason ?? T("没能做到，什么都没变。", "It did not work. Nothing was changed.");
}

/** What the operator is asked before a task is undone that others came after. */
export function buildsOnIt(plan: UndoPlan): string {
  const names = plan.dependents.slice(0, 4).map((task) => T(`「${task.title}」`, `“${task.title}”`)).join(T("、", ", "));
  const more = plan.dependents.length > 4 ? T(`等 ${plan.dependents.length} 个任务`, ` and ${plan.dependents.length - 4} more`) : "";
  const begun = plan.dependents.some((task) => !["BLOCKED_DEPS", "QUEUED", "AWAITING_APPROVAL"].includes(task.status));
  const waits = plan.dependents.some((task) => ["BLOCKED_DEPS", "QUEUED", "AWAITING_APPROVAL"].includes(task.status));
  return T(`${names}${more}是接着它做的。`, `${names}${more} ${plan.dependents.length === 1 ? "builds" : "build"} on it. `)
    + (begun ? T("已经做的部分会留着，可能还会用到它的改动。", "What they did stays and may still need its change. ") : "")
    + (waits ? T("还没开始的要等它重新做好。", "Those not started wait until it is done again.") : "");
}
