// Where a task, an agent, a line of the canvas and the whole batch stand, and what changed between two readings of the
// Broker. No words, no React and no requests here; how each state looks and what it is called is in `stages.ts`.
import type { Brain, InboxItem, Run, Snapshot, Task, Usage } from "./types";

export const RUNNING = ["LEASED", "RUNNING", "MERGE_VERIFYING"];
export const OPEN_RUN = ["PLANNING", "ACTIVE", "PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT", "VERIFYING"];
export const openRuns = (runs: Run[]): Run[] => runs.filter((run) => OPEN_RUN.includes(run.status));

/** The way of a task to the project. One that merges nothing (an exploration, a read-only task) ends with its review. */
export const STEPS = ["taken", "work", "check", "review", "merge"] as const;
export type Step = (typeof STEPS)[number];
export const mergesNothing = (task: Task): boolean => Boolean(task.explore) || task.sandbox_mode === "read-only"
  || ["REVIEW", "VERIFY", "RESEARCH"].includes(task.task_type ?? "");
export const stepsOf = (task: Task): readonly Step[] => (mergesNothing(task) ? STEPS.slice(0, 4) : STEPS);

export type Is =
  | "approval" | "deps" | "queued" | "again" | "permission" | "quota" | "balance" | "offline" | "busy" // not started
  | "taken" | "work" | "env" | "quiet" | "check" | "handin" | "review" | "merge" // under way
  | "merged" | "kept" | "asks" | "conflict" | "failed" | "gone" | "undone"; // ended, or stopped
/** `you` waits for the operator, `hold` for something that comes by itself (a reset, a machine, a lock). */
export type Mood = "rest" | "hold" | "run" | "review" | "you" | "bad" | "ok";
/** `step` is the index in `STEPS`: -1 before the first, 5 after the last. `mine`: the operator can settle it now. */
export interface Phase { is: Is; step: number; mood: Mood; mine: boolean }

const about = (item: InboxItem, task: Task): boolean => item.task_id === task.task_id || Boolean(item.task_ids?.includes(task.task_id));
export const CHECKS_FAILED = ["FAILED_VERIFICATION", "FAILED_HYGIENE"];
const WAITING: Record<string, Is> = { dependencies: "deps", permission: "permission", quota: "quota", balance: "balance", agent_offline: "offline", agent_busy: "busy" };

export function phase(task: Task, inbox: InboxItem[] = []): Phase {
  const mine = inbox.some((item) => about(item, task));
  const say = (is: Is, step: number, mood: Mood): Phase => ({ is, step, mood, mine });
  const report = task.verification?.report_status;
  const stoppedAt = CHECKS_FAILED.includes(report ?? "") ? 2 : report === "SUCCESS" ? 4 : 1;
  switch (task.status) {
    case "AWAITING_APPROVAL": return say("approval", -1, "hold"); // the project's card asks, once for all of them
    case "BLOCKED_DEPS": return say("deps", -1, "rest");
    case "QUEUED": case "FAILED_RETRYABLE": {
      const is = WAITING[task.waiting?.reason ?? ""] ?? (task.permission?.waiting ? "permission" : task.attempt_no > 1 ? "again" : "queued");
      return say(is, -1, ["queued", "again", "deps", "busy"].includes(is) ? "rest" : mine ? "you" : "hold");
    }
    case "LEASED": return say("taken", 0, "run");
    case "RUNNING":
      if (task.stage === "LEASED" || task.stage === "PREPARING_WORKTREE") return say("taken", 0, "run");
      if (task.stage === "VERIFYING") return say("check", 2, "run");
      if (task.stage === "PUSHING") return say("handin", 3, "run");
      if (task.progress?.env_wait) return say("env", 1, "hold");
      return task.progress?.stalled ? say("quiet", 1, mine ? "you" : "hold") : say("work", 1, "run");
    case "IN_REVIEW": return say("review", 3, mine ? "you" : "review");
    case "MERGE_VERIFYING": return say("merge", 4, "run");
    case "ACCEPTED": return say(mergesNothing(task) ? "kept" : "merged", 5, "ok");
    case "NEEDS_DECISION": return say("asks", stoppedAt, mine ? "you" : "review");
    case "MERGE_CONFLICT": return say("conflict", 4, "bad");
    case "FAILED_EXHAUSTED": return say("failed", stoppedAt, "bad");
    default: return say(isUndone(task) ? "undone" : "gone", -1, "rest");
  }
}

/** Its change was taken out of the project again and nobody has started it since. */
export const isUndone = (task: { status: string; undo?: unknown }): boolean => task.status === "CANCELLED" && Boolean(task.undo);
export const isGone = (task: Task): boolean => ["CANCELLED", "DROPPED"].includes(task.status) || Boolean(task.archived_at);

export interface Told { task: Task; phase: Phase }
export interface AgentNow {
  main: Told | null; // the task the card tells about
  others: { going: number; reviewed: number; waiting: number; stopped: number }; // its other tasks in the open batches
}

const URGENT: Mood[] = ["you", "bad", "run", "review", "hold", "rest", "ok"];

/** What an agent's card tells about: the task the operator can settle there (`asked`), else the most telling one. Of two alike it
 *  stays with the one that was planned first, so the card does not change its subject from one reading to the next. */
export function agentNow(agentId: string, runs: Run[], inbox: InboxItem[], asked?: string | null): AgentNow {
  const told = (run: Run) => run.tasks.filter((t) => t.target_agent === agentId && !isGone(t)).map((task): Told => ({ task, phase: phase(task, inbox) }));
  const all = openRuns(runs).flatMap(told).filter((t) => t.phase.mood !== "ok");
  const settle = asked ? runs.flatMap(told).find((t) => t.task.task_id === asked) : undefined;
  const main = settle ?? [...all].sort((a, b) => URGENT.indexOf(a.phase.mood) - URGENT.indexOf(b.phase.mood))[0] ?? null;
  const others = { going: 0, reviewed: 0, waiting: 0, stopped: 0 };
  for (const { task, phase: p } of all) {
    if (task === main?.task) continue;
    if (p.mood === "bad" || p.is === "asks") others.stopped += 1;
    else if (p.step < 0) others.waiting += 1;
    else if (p.is === "review") others.reviewed += 1;
    else others.going += 1;
  }
  return { main, others };
}

/** What a planner's running turn does. Null while it runs none; `elsewhere` when the turn is about another project. */
export type Planning = "plan" | "review" | "talk" | "wrap" | "solve" | "elsewhere";
export function planning(brain: Brain | undefined, projectId: string): Planning | null {
  const turn = brain?.turn;
  if (!turn) return null;
  if (turn.project_id && turn.project_id !== projectId) return "elsewhere";
  if (turn.about.includes("brain.message")) return "talk";
  if (turn.about.includes("run.planning_requested")) return "plan";
  if (turn.about.includes("task.submitted")) return "review";
  // What is left of the events a planner is woken for: a batch that ended, and everything that went wrong.
  return turn.about.length > 0 && turn.about.every((type) => type === "run.completed") ? "wrap" : "solve";
}

/** Whether a batch waits for the user's words: its planner's turn is over and nothing was handed out, so it asked back. */
export function asksBack(run: Run, brains: Brain[]): boolean {
  const brain = run.tasks.length ? undefined : brains.find((b) => b.brain_id === run.owner_brain_id && !b.revoked_at);
  return Date.parse(brain?.rests_since ?? "") > Date.parse(run.started_at);
}

/** Whether the planner's running turn has this result before it: what was handed in later waits for the next one. */
export function isReviewed(task: Task, brain: Brain | undefined, projectId: string): boolean {
  return planning(brain, projectId) === "review" && task.status === "IN_REVIEW" && Date.parse(task.updated_at) <= Date.parse(brain!.turn!.started_at) + 1000;
}

export type Flow = "rest" | "hold" | "work" | "check" | "merge" | "review" | "reviewing" | "you" | "bad";
/** The state of a line and how many tasks are in it. `back`: it goes from the line's target to its source. */
export interface LineState { is: Flow; n: number; back?: boolean }
const REST: LineState = { is: "rest", n: 0 };
const first = (...states: [Flow, unknown[], boolean?][]): LineState => {
  const found = states.find(([, tasks]) => tasks.length);
  return found ? { is: found[0], n: found[1].length, ...(found[2] ? { back: true } : {}) } : REST;
};
const tasksOf = (agentId: string, runs: Run[], inbox: InboxItem[]) => openRuns(runs).flatMap((run) => run.tasks
  .filter((t) => t.target_agent === agentId && !isGone(t)).map((task) => ({ run, task, phase: phase(task, inbox) })));

/** From an agent to the project it changes: what is on its way there. With a planner beside it (`hasPlanner`), what has not
 *  begun and what is reviewed shows on the planner's line instead. */
export function projectLine(agentId: string, runs: Run[], inbox: InboxItem[], hasPlanner: boolean): LineState {
  const all = tasksOf(agentId, runs, inbox).filter(({ phase: p }) => p.step >= 0 || !hasPlanner);
  const at = (test: (p: Phase) => boolean) => all.filter(({ phase: p }) => test(p));
  return first(
    ["you", at((p) => p.mood === "you")], ["bad", at((p) => p.mood === "bad")], ["merge", at((p) => p.is === "merge")],
    ["check", at((p) => p.is === "check")], ["work", at((p) => p.mood === "run")],
    ["hold", at((p) => p.mood === "hold" && p.is !== "approval")], ["review", hasPlanner ? [] : at((p) => p.mood === "review")],
  );
}

/** From a planner to an agent it gives work to: what waits to begin there, and what came back for its review. */
export function plannerLine(brain: Brain | undefined, agentId: string, projectId: string, runs: Run[], inbox: InboxItem[]): LineState {
  if (!brain) return REST;
  const all = tasksOf(agentId, runs, inbox);
  const given = all.filter(({ task, phase: p }) => p.step < 0 && (!task.dispatcher || task.dispatcher === brain.brain_id));
  const back = all.filter(({ run, phase: p }) => p.mood === "review" && (!run.owner_brain_id || run.owner_brain_id === brain.brain_id));
  return first(
    ["you", given.filter(({ phase: p }) => p.mood === "you")], ["reviewing", back.filter(({ task }) => isReviewed(task, brain, projectId)), true],
    ["review", back, true], ["hold", given.filter(({ phase: p }) => p.mood === "hold" && p.is !== "approval")],
  );
}

/** The other projects an agent works for now, by name where it is known. */
export function worksFor(agentId: string, snap: Snapshot): string[] {
  return (snap.snapshot?.working_elsewhere?.[agentId] ?? []).map((id) => snap.projects.find((p) => p.project_id === id)?.name ?? id);
}
/** From an agent to the card of another project than the one shown: only while it works for that one. */
export function otherLine(agentId: string, projectId: string | undefined, snap: Snapshot): LineState {
  return projectId && snap.snapshot?.working_elsewhere?.[agentId]?.includes(projectId) ? { is: "work", n: 1 } : REST;
}

/** From an agent to an environment: only while a command of its task runs there, or waits for its turn. */
export function envLine(agentId: string, envId: string, locks: Snapshot["env_locks"]): LineState {
  const count = (list?: { agent_id?: string }[]) => (list ?? []).filter((x) => x.agent_id === agentId).length;
  const [holds, waits] = [count(locks?.[envId]?.holders), count(locks?.[envId]?.waiting)];
  return holds ? { is: "work", n: holds } : waits ? { is: "hold", n: waits } : REST;
}

export interface Batch {
  runs: Run[]; tasks: Told[]; done: number; // of the open batches, in the order they were planned
  merging: Task[]; checking: Task[]; working: number; // `working`: agents at work now
  closing: boolean; paused: boolean; since: string | null; tokens: number;
  last: Task | null; // the newest one merged, of any batch
}
export const tokens = (u?: Usage): number => (u?.input_tokens ?? 0) + (u?.cache_read_tokens ?? 0) + (u?.cache_write_tokens ?? 0) + (u?.output_tokens ?? 0);
export function batch(runs: Run[], inbox: InboxItem[]): Batch {
  const open = openRuns(runs);
  const tasks = open.flatMap((run) => run.tasks).filter((t) => !isGone(t)).map((task) => ({ task, phase: phase(task, inbox) }));
  const at = (is: Is) => tasks.filter((t) => t.phase.is === is).map((t) => t.task);
  const newest = (list: Task[]) => list.reduce<Task | null>((a, b) => (a && a.updated_at >= b.updated_at ? a : b), null);
  return {
    runs: open, tasks, done: tasks.filter((t) => t.phase.mood === "ok").length, merging: at("merge"), checking: at("check"),
    working: new Set(tasks.filter(({ task }) => ["LEASED", "RUNNING"].includes(task.status)).map((t) => t.task.target_agent)).size,
    closing: open.some((run) => run.status === "VERIFYING"), paused: open.some((run) => run.status.startsWith("PAUSED")),
    since: open.map((run) => run.started_at).filter(Boolean).sort()[0] ?? null,
    tokens: open.reduce((n, run) => n + tokens(run.usage) + tokens(run.brain_usage), 0),
    last: newest(runs.flatMap((run) => run.tasks).filter((t) => t.status === "ACCEPTED" && !mergesNothing(t))),
  };
}

export type Kind = "handover" | "handin" | "back" | "retry" | "merged" | "kept" | "failed" | "stopped" | "cancelled" | "undone" | "batchDone" | "batchStopped" | "batchPaused";
/** Something that happened between two readings. */
export interface Change { key: string; kind: Kind; agent: string | null; task: Task | null; run: Run }

/** Only the step seen from one reading to the next: whatever came between them is not made up. */
function change(was: Task | undefined, now: Task): Kind | null {
  const active = ["LEASED", "RUNNING"];
  if (!was) return active.includes(now.status) && now.attempt_no === 1 ? "handover" : null;
  const again = now.attempt_no > was.attempt_no;
  // Its checks sent it back to work within the attempt.
  if (!again && now.status === "RUNNING" && (now.progress?.fix_round ?? 0) > (was.progress?.fix_round ?? 0)) return "retry";
  if (was.status === now.status && !again) return null;
  switch (now.status) {
    case "ACCEPTED": return was.status === "ACCEPTED" ? null : mergesNothing(now) ? "kept" : "merged";
    case "FAILED_EXHAUSTED": return "failed";
    case "NEEDS_DECISION": case "MERGE_CONFLICT": return "stopped";
    case "CANCELLED": case "DROPPED": return isUndone(now) ? "undone" : "cancelled";
    case "IN_REVIEW": return "handin";
    default:
      if (again) {
        if (["IN_REVIEW", "NEEDS_DECISION", "MERGE_CONFLICT", "FAILED_EXHAUSTED"].includes(was.status)) return "back";
        return CHECKS_FAILED.includes(now.verification?.report_status ?? "") ? "retry" : null; // the report of the attempt that ended
      }
      return active.includes(now.status) && !active.includes(was.status) && now.attempt_no === 1 ? "handover" : null;
  }
}

export function changes(before: Run[], after: Run[]): Change[] {
  const old = new Map(before.map((run) => [run.run_id, run]));
  const known = new Map(before.flatMap((run) => run.tasks).map((t) => [t.task_id, t]));
  return after.flatMap((run): Change[] => {
    const was = old.get(run.run_id);
    const found = run.tasks.flatMap((task): Change[] => {
      const kind = task.archived_at ? null : change(known.get(task.task_id), task);
      return kind ? [{ key: `${task.task_id}:${task.attempt_no}:${kind}${task.progress?.fix_round ?? ""}`, kind, agent: task.target_agent, task, run }] : [];
    });
    const closed = was && OPEN_RUN.includes(was.status) && !OPEN_RUN.includes(run.status);
    const paused = was && !was.status.startsWith("PAUSED") && run.status.startsWith("PAUSED");
    const end: Kind | null = closed ? (run.status === "COMPLETED" ? "batchDone" : "batchStopped") : paused ? "batchPaused" : null;
    // A batch that is stopped takes its tasks along: said once, not for each of them.
    const each = end === "batchStopped" ? found.filter((c) => c.kind !== "cancelled") : found;
    return [...each, ...(end ? [{ key: `${run.run_id}:${end}`, kind: end, agent: null, task: null, run }] : [])];
  });
}

/** Two readings far apart (the computer slept, the server was gone) are not compared: what is long past is not news. */
export const GAP_MS = 25_000;
export const inStep = (before: number, after: number): boolean => after - before < GAP_MS;

/** One thing that waits for the operator, told apart from every other. */
export const inboxKey = (item: InboxItem): string =>
  [item.kind, item.run_id, item.task_id, item.agent_id, item.message_id, item.note_id, item.rule_id, item.code].join(" ");

/** What waits for the operator now and did not before. */
export function newlyAsked(before: InboxItem[], after: InboxItem[]): InboxItem[] {
  const known = new Set(before.map(inboxKey));
  return after.filter((item) => !known.has(inboxKey(item)));
}
