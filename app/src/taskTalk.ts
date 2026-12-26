// A task shown as a conversation of its own: what was said and done in it, in order, and what a message to it does now.
import { T } from "./i18n";
import { step } from "./TaskWork";
import type { Attempt, Run, TaskDetail } from "./types";

export interface Step { id: string; text: string; tone: "" | "ok" | "wait"; at: string }
export type Entry =
  | { kind: "said"; id: string; at: string; mine: boolean; text: string; first?: boolean; back?: boolean; cut?: boolean }
  | { kind: "steps"; id: string; steps: Step[] }
  | { kind: "report"; id: string; at: string; attempt: Attempt };

const OPERATOR = ["operator", "studio"];
const REPORTED = ["task.submitted", "task.failed_retryable", "task.failed_exhausted", "task.needs_decision", "task.environment_retry"];
const FOLLOW_UP = "\n\n(Derived follow-up from accepted task `";

/** A task's title as it stands inside a sentence: without the mark of a follow-up and without its own full stop. */
export const plainTitle = (title: string): string => title.replace(/^\[续\] /, "").replace(/(?<=[^。])。$/, "");

/** What the task was asked, without what the system adds: the request, later additions, and the task it goes on from. */
export function asked(objective: string): { text: string; added: string[]; from: string | null } {
  const [first = "", ...added] = objective.split(/\n\n## Amendment \(\d{4}-\d\d-\d\d\)\n/);
  const [text = "", rest] = first.split("\n\n## Canvas Topology")[0]!.split(FOLLOW_UP);
  return { text, added, from: rest?.split("`")[0] ?? null };
}

export function timeline(detail: TaskDetail, name: (id: string) => string, planner?: { id: string | null; name: string }): Entry[] {
  const out: Entry[] = [];
  const { text, added } = asked(detail.task.spec.objective.summary);
  const reports = new Map(detail.attempts.filter((a) => a.report).map((a) => [a.attempt_no, a]));
  const add = (one: Step) => {
    const last = out.at(-1);
    if (last?.kind !== "steps") out.push({ kind: "steps", id: one.id, steps: [one] });
    else if (last.steps.at(-1)!.text !== one.text) last.steps.push(one);
  };
  // The server sends the newest events: when a long task's first ones are gone, its request still opens it.
  if (!detail.events.some((ev) => ev.event_type === "task.created" && !ev.attempt_no)) {
    out.push({ kind: "said", id: "request", at: "", mine: false, text: [text, ...added.splice(0)].join("\n\n"), first: true });
  }
  for (const ev of detail.events) {
    const p = ev.payload ?? {};
    const at = ev.occurred_at;
    const id = ev.event_id;
    const mine = OPERATOR.includes(ev.actor?.id ?? "");
    const attempt = ev.attempt_no === null ? undefined : reports.get(ev.attempt_no);
    if (attempt && REPORTED.includes(ev.event_type)) {
      reports.delete(attempt.attempt_no);
      out.push({ kind: "report", id: `${id}-report`, at, attempt });
    }
    if (ev.event_type === "task.created") {
      const again = String(p.message || p.said || "");
      if (!ev.attempt_no) { out.push({ kind: "said", id, at, mine, text, first: true }); continue; }
      if (p.objective_append) {  // these words are also in the request, there in full
        const more = added.shift();
        if (more) out.push({ kind: "said", id, at, mine, text: more });
        continue;
      }
      if (again) { out.push({ kind: "said", id, at, mine, text: again, cut: Boolean(p.message) && again.length >= 300 }); continue; }
    } else if (ev.event_type === "task.spec_amended" && p.objective_append) {
      const more = added.shift();
      if (more) out.push({ kind: "said", id, at, mine, text: more });
      continue;
    } else if (ev.event_type === "task.rejected" && p.feedback) {
      out.push({ kind: "said", id, at, mine, text: String(p.feedback), back: true, cut: String(p.feedback).length >= 500 });
      continue;
    } else if (ev.event_type === "task.accepted" && !p.exploration && !p.restored && (mine || (planner?.id && ev.actor?.id === planner.id))) {
      const who = planner?.name ?? "";
      add({ id, at, tone: "ok", text: mine ? T("你批准了，已合入", "You approved it; it is merged") : T(`${who} 批准了，已合入`, `${who} approved it; it is merged`) });
      continue;
    }
    const s = step(ev, name);
    if (s) add({ id, at, ...s });
  }
  for (const attempt of [...reports.values()].sort((a, b) => a.attempt_no - b.attempt_no)) {
    out.push({ kind: "report", id: `report-${attempt.attempt_no}`, at: attempt.finished_at ?? "", attempt });
  }
  return out;
}

/** What sending a message to the task does now: which route takes it, or why it cannot be sent. */
export function nextStep(status: string, other: { run: boolean; closed: boolean; undone?: boolean }): { how: "add" | "note" | "retry" | "continue" | null; hint: string } {
  if (other.closed) return { how: null, hint: T("这个对话只能看", "This conversation can only be read") };
  if (status === "ACCEPTED") return { how: "continue", hint: T("接着说：会在合入的结果上开一个新任务", "Go on: this starts a new task on the merged result") };
  if (status === "LEASED" || status === "RUNNING") return { how: "note", hint: T("先说，它做完这一轮就接着做", "Say it now; it goes on with it when this round is done") };
  if (status === "MERGE_VERIFYING") return { how: null, hint: T("正在合入，马上就好", "It is being merged, one moment") };
  if (status === "AWAITING_APPROVAL") return { how: null, hint: T("先同意开始，才能接着说", "Give your go-ahead first") };
  if (status === "QUEUED" || status === "BLOCKED_DEPS") return { how: "add", hint: T("还没开始：补充的话会加进任务里", "Not started yet: what you add goes into the task") };
  if (other.run) return { how: null, hint: T("这个对话正在做另一批，做完再接着这一个", "This conversation is busy with another batch; go on here when it has finished") };
  if (status === "MERGE_CONFLICT") return { how: "retry", hint: T("说一句，它会在最新的代码上重做", "Add a word and it redoes this on the latest code") };
  if (other.undone) return { how: "retry", hint: T("说一句，它会从现在的代码重新做", "Add a word and it does this again from the present code") };
  return { how: "continue", hint: T("接着说：它会继续改这个任务", "Go on: it keeps working on this task") };
}

/** When words that wait for the agent reach it, or why they will not by themselves. */
export function noteState(status: string): { held: boolean; text: string } {
  if (status === "LEASED" || status === "RUNNING") return { held: false, text: T("等它做完这一轮就发给它", "It gets this when this round is done") };
  if (status === "QUEUED" || status === "BLOCKED_DEPS") return { held: false, text: T("它下一次开始时会带上", "Goes along when it starts again") };
  return { held: true, text: T("它停下来了，这句还没发。先看看情况，再决定要不要发", "It stopped, so this was not sent. See what happened, then decide") };
}

/** The runs of a conversation and whether one other than the task's own is under way. */
export function anotherOpen(runs: Run[], runIds: string[], taskRun: string, open: string[]): boolean {
  const own = runs.find((r) => r.run_id === taskRun);
  return !(own && open.includes(own.status)) && runs.some((r) => r.run_id !== taskRun && runIds.includes(r.run_id) && open.includes(r.status));
}
