// How every state looks and what it is called: one table for the canvas, and for the chat when it shows the same.
// A colour is the mood's CSS variable `--m-<mood>` in app.css, where the durations are too (`--t-quick`, `--t-draw`).
import type { Flow, Is, Kind, Mood, Phase, Planning, Step } from "./flow";
import { T } from "./i18n";
import type { Stand } from "./State";

/** The marks that say what happens; `Marks.tsx` draws them. */
export type Glyph = "taken" | "work" | "check" | "review" | "merge" | "you" | "ok" | "bad" | "hold" | "back" | "hand" | "in" | "stop";

export const STEP_LOOK: Record<Step, { glyph: Glyph; say: () => string }> = {
  taken: { glyph: "taken", say: () => T("领取", "Taken") }, work: { glyph: "work", say: () => T("在做", "Working") },
  check: { glyph: "check", say: () => T("检查", "Checks") }, review: { glyph: "review", say: () => T("审查", "Review") },
  merge: { glyph: "merge", say: () => T("合入", "Merge") },
};

/** A task's state. `say` for what its agent or the planner does; what waits for the operator is said by its button's headline. */
export const STATE_LOOK: Record<Is, { glyph: Glyph; say: () => string }> = {
  approval: { glyph: "hold", say: () => T("等你同意开始", "Waits for your OK") }, deps: { glyph: "hold", say: () => T("等前面的任务", "Waits for others") },
  queued: { glyph: "hold", say: () => T("排队中", "Queued") }, again: { glyph: "back", say: () => T("马上再做", "Goes again soon") },
  permission: { glyph: "you", say: () => T("等你允许", "Needs your OK") }, quota: { glyph: "hold", say: () => T("等额度", "Waits for quota") },
  balance: { glyph: "hold", say: () => T("等充值", "Waits for a top-up") }, busy: { glyph: "hold", say: () => T("等它忙完别的", "Waits its turn") },
  offline: { glyph: "hold", say: () => T("等电脑上线", "Computer offline") }, taken: { glyph: "taken", say: () => T("准备中", "Getting ready") },
  work: { glyph: "work", say: () => T("在做", "Working") }, env: { glyph: "hold", say: () => T("等环境空出来", "Waits for Env") },
  quiet: { glyph: "hold", say: () => T("很久没动静", "Gone quiet") }, check: { glyph: "check", say: () => T("检查中", "Checking") },
  handin: { glyph: "in", say: () => T("正在交回", "Handing in") }, review: { glyph: "review", say: () => T("等审查", "Waits for review") },
  merge: { glyph: "merge", say: () => T("合入中", "Merging") }, merged: { glyph: "ok", say: () => T("已合入", "Merged") },
  kept: { glyph: "ok", say: () => T("做完了", "Done") }, asks: { glyph: "review", say: () => T("等规划者决定", "Orchestrator decides") },
  conflict: { glyph: "bad", say: () => T("合入冲突", "Merge conflict") }, failed: { glyph: "bad", say: () => T("没做成", "Failed") },
  gone: { glyph: "stop", say: () => T("已取消", "Cancelled") }, undone: { glyph: "back", say: () => T("已撤销", "Undone") },
};

/** The shape for a state (`State.tsx`). */
export const standIcon = (p: Pick<Phase, "is" | "mood">): Stand => (["gone", "undone"].includes(p.is) ? "gone" : p.mood === "rest" || p.mood === "hold" ? "wait" : p.mood);

/** In a few words where a task stands; `reviewed`: the planner has it before it right now. */
export function stateWords(p: Phase, more: { checked?: { index: number; total: number }; reviewed?: boolean } = {}): string {
  if (p.is === "review") return p.mine ? T("等你批准", "Needs your OK") : more.reviewed ? T("规划者在审查", "In review") : STATE_LOOK.review.say();
  if (p.is === "asks" && p.mine) return T("等你决定", "You decide");
  if (p.is === "check" && more.checked && more.checked.total > 1) return T(`检查中 ${more.checked.index}/${more.checked.total}`, `Checking ${more.checked.index}/${more.checked.total}`);
  return STATE_LOOK[p.is].say();
}

/** A line: the mark in its middle and its word. Work itself needs none, a light runs along it. */
export const LINE_LOOK: Record<Flow, { mood: Mood; glyph: Glyph | null; say: () => string }> = {
  rest: { mood: "rest", glyph: null, say: () => "" }, work: { mood: "run", glyph: null, say: () => T("在做", "Working") },
  check: { mood: "run", glyph: "check", say: () => T("检查", "Checks") }, merge: { mood: "run", glyph: "merge", say: () => T("合入", "Merge") },
  review: { mood: "review", glyph: "review", say: () => T("等审查", "To review") }, reviewing: { mood: "review", glyph: "review", say: () => T("审查中", "In review") },
  hold: { mood: "hold", glyph: "hold", say: () => T("在等", "Waits") }, you: { mood: "you", glyph: "you", say: () => T("等你", "You") },
  bad: { mood: "bad", glyph: "bad", say: () => T("没做成", "Failed") },
};

/** An event: how the line it runs along is drawn once. `back` from the line's target to its source; `half`: it does not arrive. */
export const EVENT_LOOK: Record<Kind, { mood: Mood; glyph: Glyph; line: "give" | "project" | null; back?: boolean; half?: boolean; say: () => string }> = {
  handover: { mood: "run", glyph: "hand", line: "give", say: () => T("派出", "Handed over") },
  handin: { mood: "review", glyph: "in", line: "give", back: true, say: () => T("交回", "Handed in") },
  back: { mood: "review", glyph: "back", line: "give", say: () => T("再做", "Sent back") },
  retry: { mood: "bad", glyph: "bad", line: "project", half: true, say: () => T("没通过检查", "Checks failed") },
  merged: { mood: "ok", glyph: "ok", line: "project", say: () => T("已合入", "Merged") },
  kept: { mood: "ok", glyph: "ok", line: null, say: () => T("做完了", "Done") },
  failed: { mood: "bad", glyph: "bad", line: "project", half: true, say: () => T("没做成", "Failed") },
  stopped: { mood: "bad", glyph: "bad", line: "project", half: true, say: () => T("停下了", "Stopped") },
  cancelled: { mood: "rest", glyph: "stop", line: null, say: () => T("已取消", "Cancelled") },
  undone: { mood: "rest", glyph: "back", line: null, say: () => T("已撤销", "Undone") },
  batchDone: { mood: "ok", glyph: "ok", line: null, say: () => T("这一批做完了", "The batch is done") },
  batchStopped: { mood: "rest", glyph: "stop", line: null, say: () => T("这一批停止了", "The batch was stopped") },
  batchPaused: { mood: "you", glyph: "hold", line: null, say: () => T("这一批暂停了", "The batch is paused") },
};

export const PLANNING_SAYS: Record<Planning, () => string> = {
  plan: () => T("正在拆任务", "Splitting the work"), review: () => T("正在审查结果", "Reviewing results"), talk: () => T("正在回你的话", "Answering you"),
  wrap: () => T("正在给这一批收尾", "Closing the batch"), solve: () => T("正在处理出问题的地方", "Sorting out a problem"), elsewhere: () => T("在忙另一个项目", "Busy with another project"),
};

/** How long a drawn line and the outcome on a card stay, in milliseconds. */
export const LINE_STAYS = 2600;
export const OUTCOME_STAYS = 6000;
