// The tasks of a conversation as trees: which cards of the talk a tree stands for, which notes it takes in, and what it tells
// about each task. No words, no React and no requests here; how a state looks and what it is called is in `stages.ts`.
import { CHECKS_FAILED, OPEN_RUN, isGone, mergesNothing, phase, type Phase } from "./flow";
import type { FeedCard, InboxItem, Level, Run, Task, TaskLine } from "./types";

/** What happened to a task before it got where it stands: an attempt that failed, work sent back, a permission given. */
export interface Past { kind: "failed" | "back" | "granted"; no: number | null; at: string; status?: string | null; checks?: string[]; text?: string; level?: Level }
export interface Branch {
  id: string; title: string; agent: string | null; explore: boolean; past: Past[];
  result: string | null; // what its agent said when it handed in last
  ended: "ok" | "bad" | "gone" | "undone" | null; at: string; // as the talk tells it, for a task the snapshot does not hold any more
}
/** `planned`: what a planner made of a goal. Else one task the operator gave to an agent. */
export interface Tree { key: string; runId: string | null; planned: boolean; at: string; branches: Branch[] }
/** A card of the talk: shown as it is, with the tree it stands for, or with how many tasks a plan got later. */
/** `begun`: its tasks are there to see, so that it started needs no word any more. */
export interface Place { card: FeedCard; tree?: Tree; begun?: boolean }

export const linesOf = (card: FeedCard): TaskLine[] => card.tasks ?? (card.task ? [card.task] : []);
/** One tree for the tasks of a batch. What happens to them is told there, so the notes about it leave the talk; what the operator
 *  and the planner say, and whatever is about the whole batch, stays. The tree is the last thing in the talk while its batch goes
 *  on, and stands right above the result once there is one. */
export function arrange(cards: FeedCard[]): Place[] {
  const places: Place[] = [];
  const known = new Map<string, Branch>();
  const planned = new Map<string | null, Tree>();
  const show = (place: Place) => places.push(place);
  const branch = (line: TaskLine, at: string): Branch => {
    const made: Branch = { id: line.task_id, title: line.title ?? line.task_id, agent: line.target_agent, explore: Boolean(line.explore), past: [], result: null, ended: null, at };
    known.set(made.id, made);
    return made;
  };
  for (const card of cards) {
    const lines = linesOf(card);
    const about = lines.flatMap((line) => known.get(line.task_id) ?? []);
    const all = lines.length > 0 && about.length === lines.length; // a row tells it
    switch (card.kind) {
      case "tasks_dispatched": case "plan_proposed": {
        for (const one of about) one.ended = null; // it is done again
        const fresh = lines.filter((line) => !known.has(line.task_id));
        if (card.by === "operator") {
          if (fresh.length) show({ card, tree: { key: `task ${fresh[0]!.task_id}`, runId: card.run_id, planned: false, at: card.at, branches: fresh.map((line) => branch(line, card.at)) } });
          else if (card.text) show({ card });
          continue;
        }
        if (!fresh.length) continue;
        const had = planned.get(card.run_id);
        const branches = fresh.map((line) => branch(line, card.at));
        if (!had) {
          const tree: Tree = { key: `${card.run_id} ${card.seq}`, runId: card.run_id, planned: true, at: card.at, branches };
          show({ card, tree });
          planned.set(card.run_id, tree);
        } else had.branches.push(...branches);
        continue;
      }
      case "plan_rejected": planned.delete(card.run_id); break; // the next plan of this batch is a tree of its own
      case "review_ready": for (const one of about) one.result = card.digest?.summary ?? null; if (all) continue; break;
      case "attempt_failed": case "task_failed": case "sent_back": case "permission_granted":
        for (const one of about) {
          one.past.push({
            kind: card.kind === "sent_back" ? "back" : card.kind === "permission_granted" ? "granted" : "failed", no: card.attempt_no ?? null, at: card.at,
            status: card.report_status, checks: names(card), text: card.feedback, level: card.level,
          });
          if (card.kind === "task_failed") Object.assign(one, { ended: "bad", at: card.at });
        }
        if (all) continue;
        break;
      case "accepted": case "explored": case "restored": case "cancelled": case "undone":
        for (const one of about) Object.assign(one, { ended: card.kind === "cancelled" ? "gone" : card.kind === "undone" ? "undone" : "ok", at: card.at });
        if (all) continue;
        break;
      case "closing_check": if (planned.has(card.run_id)) continue; break; // the first row of the tree says it while it lasts
    }
    show({ card });
  }
  return settle(places);
}

/** What a finished batch counts, after a task of it was undone or put back: the cards of an earlier reading say how it was then. */
function recount(known: FeedCard[], fresh: FeedCard[]): FeedCard[] {
  const by = new Map<string | null, number>();
  for (const card of fresh) if (card.kind === "undone" || card.kind === "restored") by.set(card.run_id, (by.get(card.run_id) ?? 0) + (card.kind === "undone" ? 1 : -1) * linesOf(card).length);
  return known.map((card) => {
    const n = by.get(card.run_id);
    return n && card.counts ? { ...card, counts: { ...card.counts, accepted: card.counts.accepted - n, cancelled: card.counts.cancelled + n, undone: (card.counts.undone ?? 0) + n } } : card;
  });
}

/** The cards of a talk with the next ones. `whole`: the known ones came with an earlier reading; the pages of one reading all
 *  tell the counts of the same moment. */
export const grown = (known: FeedCard[], whole: boolean, fresh: FeedCard[]): FeedCard[] => (fresh.length ? [...(whole ? recount(known, fresh) : known), ...fresh] : known);

/** A report written on the way is no end; one that stands for the result has its counts. */
const ends = (card: FeedCard): boolean => card.kind === "run_completed" || card.kind === "run_aborted" || (card.kind === "milestone_report" && Boolean(card.counts));
function settle(places: Place[]): Place[] {
  const runs = new Set(places.flatMap((p) => (p.tree?.planned && p.card.run_id ? [p.card.run_id] : [])));
  let list = places.filter((p) => !(p.card.kind === "run_started" && runs.has(p.card.run_id ?? "") && (p.card.started_by !== "operator" || p.card.from_message_id)))
    .map((p) => (p.card.kind === "run_started" && runs.has(p.card.run_id ?? "") ? { ...p, begun: true } : p));
  // The planner's report and the note that the batch is done are one result; it stays where the first of them came.
  for (const done of list.filter((p) => p.card.kind === "run_completed")) {
    const report = list.filter((p) => p.card.kind === "milestone_report" && p.card.run_id === done.card.run_id).at(-1);
    if (!report) continue;
    const [first, second] = list.indexOf(done) < list.indexOf(report) ? [done, report] : [report, done];
    const one: Place = { card: { ...report.card, seq: first.card.seq, counts: done.card.counts ?? { accepted: 0, failed: 0, cancelled: 0 } } };
    list = list.flatMap((p) => (p === first ? [one] : p === second ? [] : [p]));
  }
  const trees = list.filter((p) => p.tree?.planned);
  for (const tree of trees) {
    if (trees.some((p) => p !== tree && p.card.run_id === tree.card.run_id && p.card.seq > tree.card.seq)) continue; // a plan that was sent back stays where it was
    const rest = list.filter((p) => p !== tree);
    const end = rest.findIndex((p) => ends(p.card) && p.card.run_id === tree.card.run_id && p.card.seq > tree.card.seq);
    list = end < 0 ? [...rest, tree] : [...rest.slice(0, end), tree, ...rest.slice(end)];
  }
  return list;
}
/** The checks that did not pass: a task's card names them, a closing check's describes them. */
export const names = (card: FeedCard): string[] => ((card.failed_checks ?? []) as (string | { name?: string })[]).map((c) => (typeof c === "string" ? c : c.name ?? "")).filter(Boolean);

/** `task` is null once the snapshot does not hold it any more; `now` too when nothing tells how it ended. */
export interface Row extends Branch { task: Task | null; now: Phase | null }
export function rowOf(one: Branch, tasks: Map<string, Task>, inbox: InboxItem[]): Row {
  const task = tasks.get(one.id) ?? null;
  const as = (is: Phase["is"], step: number, mood: Phase["mood"]): Phase => ({ is, step, mood, mine: false });
  const now = task ? phase(task, inbox) : one.ended === "ok" ? as(one.explore ? "kept" : "merged", 5, "ok") : one.ended === "bad" ? as("failed", 2, "bad")
    : one.ended === "gone" || one.ended === "undone" ? as(one.ended, -1, "rest") : null;
  return { ...one, title: task?.title ?? one.title, agent: task?.target_agent ?? one.agent, task, now };
}

/** What a row says about the time before: the newest failure or return, until the task is done. The attempt it ended with is
 *  told by where the task stands. */
export function kept(row: Row): Past | null {
  if (!row.now || ["ok"].includes(row.now.mood) || ["gone", "undone"].includes(row.now.is)) return null;
  const before = row.past.filter((p) => p.kind !== "granted" && !(p.kind === "failed" && row.now!.is === "failed" && (p.no ?? 0) >= (row.task?.attempt_no ?? 0)));
  return before.at(-1) ?? null;
}
export const byChecks = (past: Past): boolean => CHECKS_FAILED.includes(past.status ?? "");

/** More tasks than this: the ones that need no look stand together. */
export const LIMIT = 8;
/** `news`: tasks something just happened to; they stay in sight until it was seen. */
export function fold(rows: Row[], news: Set<string>): { done: Row[]; shown: Row[]; later: Row[] } {
  const at = (row: Row): "done" | "shown" | "later" => {
    if (rows.length <= LIMIT || news.has(row.id) || !row.now) return "shown";
    if (row.now.mood === "ok") return "done";
    const waits = row.now.step < 0 && row.now.mood !== "you" && !["approval", "gone", "undone"].includes(row.now.is);
    return waits && (row.task?.attempt_no ?? 1) < 2 && !row.past.length ? "later" : "shown";
  };
  const put = { done: [] as Row[], shown: [] as Row[], later: [] as Row[] };
  for (const row of rows) put[at(row)].push(row);
  return put;
}

export interface Count { total: number; done: number; merges: boolean; working: number; again: number; asks: InboxItem[] }
export function count(tree: Tree, rows: Row[], inbox: InboxItem[]): Count {
  const live = rows.filter((row) => !(row.task ? isGone(row.task) : ["gone", "undone"].includes(row.now?.is ?? "")));
  const ids = new Set(rows.map((row) => row.id));
  return {
    total: live.length, done: live.filter((row) => row.now?.mood === "ok").length,
    merges: live.some((row) => (row.task ? !mergesNothing(row.task) : !row.explore)),
    working: new Set(live.filter((row) => ["LEASED", "RUNNING"].includes(row.task?.status ?? "")).map((row) => row.agent)).size,
    again: live.reduce((n, row) => n + Math.max((row.task?.attempt_no ?? 1) - 1, row.past.filter((p) => p.kind === "failed" || p.kind === "back").length - Number(row.now?.is === "failed")), 0),
    asks: inbox.filter((item) => (item.task_id ? ids.has(item.task_id) : item.task_ids ? item.task_ids.some((id) => ids.has(id)) : item.run_id !== null && item.run_id === tree.runId && item.kind !== "brain_message")),
  };
}

/** How many places stand before the tree of the batch that goes on: the last one when there is such a tree. */
export const before = (places: Place[], active: string | null | undefined): number =>
  places.length - Number(Boolean(active && places.at(-1)?.tree?.planned && places.at(-1)!.card.run_id === active));

/** Whether work on the tree may still go on. */
export const isOpen = (run: Run | undefined): boolean => Boolean(run && OPEN_RUN.includes(run.status));
/** The trees that are one line: their batch is over and the conversation went on to another plan. */
export function past(places: Place[], runs: Run[]): Set<string> {
  const trees = places.flatMap((place) => (place.tree?.planned ? [place.tree] : []));
  const open = new Set(runs.filter(isOpen).map((run) => run.run_id));
  return new Set(trees.filter((tree, i) => i < trees.length - 1 && !(tree.runId !== null && open.has(tree.runId) && !trees.slice(i + 1).some((later) => later.runId === tree.runId))).map((tree) => tree.key));
}
