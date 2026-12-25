import { describe, expect, it } from "vitest";
import { LIMIT, arrange, before, byChecks, count, fold, kept, past, rowOf, type Place, type Row } from "./taskTree";
import type { FeedCard, InboxItem, Run, Task } from "./types";

let seq = 0;
const line = (id: string) => ({ task_id: id, title: `Title ${id}`, target_agent: "x" });
const card = (kind: string, ids: string[] = [], more: Partial<FeedCard> = {}): FeedCard => {
  const many = ["tasks_dispatched", "plan_proposed", "accepted", "explored", "cancelled"].includes(kind);
  return { seq: (seq += 1), at: `2026-12-24T10:00:${String(seq % 60).padStart(2, "0")}Z`, kind, run_id: "r", ...(many ? { tasks: ids.map(line) } : ids.length ? { task: line(ids[0]!) } : {}), ...more };
};
const task = (id: string, status: string, more: Partial<Task> = {}): Task => ({
  task_id: id, run_id: "r", title: `Title ${id}`, status, target_agent: "x", attempt_no: 1, updated_at: "2026-12-24T10:00:00Z", ...more,
});
const run = (tasks: Task[], more: Partial<Run> = {}): Run => ({ run_id: "r", title: "r", status: "ACTIVE", started_at: "2026-12-24T09:00:00Z", tasks, ...more });
const ask = (kind: string, id: string | null, more: Partial<InboxItem> = {}): InboxItem => ({ kind, run_id: "r", task_id: id, actions: [], ...more });
const talk = (places: Place[]) => places.map((p) => (p.tree ? `tree ${p.tree.branches.map((b) => b.id).join("")}` : p.card.kind));
const rows = (places: Place[], tasks: Task[] = [], inbox: InboxItem[] = []): Row[] => places.flatMap((p) => p.tree?.branches ?? []).map((b) => rowOf(b, new Map(tasks.map((t) => [t.task_id, t])), inbox));

describe("which cards a tree stands for", () => {
  it("stands right above the result and takes in what happened to its tasks", () => {
    const places = arrange([
      card("operator_message"), card("run_started"), card("tasks_dispatched", ["a", "b"]), card("tasks_dispatched", ["c"]), card("review_ready", ["a"]),
      card("attempt_failed", ["b"], { attempt_no: 1, report_status: "FAILED_VERIFICATION", failed_checks: ["unit"] }), card("accepted", ["a"]),
      card("brain_reply"), card("sent_back", ["b"], { feedback: "say when it ends" }), card("task_failed", ["b"]), card("cancelled", ["c"]), card("closing_check"), card("run_completed"),
    ]);
    expect(talk(places)).toEqual(["operator_message", "brain_reply", "tree abc", "run_completed"]);
    const [a, b, c] = places[2]!.tree!.branches;
    expect([a!.ended, b!.ended, c!.ended]).toEqual(["ok", "bad", "gone"]);
    expect(b!.past.map((p) => [p.kind, p.no, p.checks, p.text])).toEqual([["failed", 1, ["unit"], undefined], ["back", null, [], "say when it ends"], ["failed", null, [], undefined]]);
  });
  it("leaves what is about the whole batch, or asks for a decision, in the talk", () => {
    const kinds = ["paused", "closing_check_failed", "needs_decision", "merge_conflict", "milestone_report", "pr_opened"];
    expect(talk(arrange([card("tasks_dispatched", ["a"]), ...kinds.map((k) => card(k, k.startsWith("needs") || k.startsWith("merge") ? ["a"] : []))]))).toEqual([...kinds, "tree a"]); // the batch goes on: its tree is the last thing
  });
  it("tasks added later join the tree, which stays the last thing in the talk until there is a result", () => {
    const places = arrange([card("tasks_dispatched", ["a"]), card("review_ready", ["a"]), card("tasks_dispatched", ["b"]), card("operator_message"), card("tasks_dispatched", ["c", "d"]), card("plan_proposed", ["e"])]);
    expect(talk(places)).toEqual(["operator_message", "tree abcde"]);
  });
  it("the report and the end of the batch are one result, right below the tree, and nothing moves it any more", () => {
    const counts = { accepted: 1, failed: 0, cancelled: 0 };
    const cards = [card("operator_message"), card("run_started", [], { started_by: "brain" }), card("tasks_dispatched", ["a"]), card("operator_message"), card("accepted", ["a"]), card("run_completed", [], { counts }),
      card("milestone_report", [], { text: "what was done" }), card("operator_message")];
    const places = arrange(cards);
    expect(talk(places)).toEqual(["operator_message", "operator_message", "tree a", "milestone_report", "operator_message"]);
    expect(places[3]!.card).toMatchObject({ seq: cards[5]!.seq, counts, text: "what was done" });
    expect(talk(arrange(cards.slice(0, 6)))).toEqual(["operator_message", "operator_message", "tree a", "run_completed"]);
    expect([before(arrange(cards.slice(0, 5)), "r"), before(places, "r"), before(places, null)]).toEqual([2, 5, 5]);
  });
  it("a plan that waits for approval is the tree, and a plan sent back leaves its place to the next one", () => {
    const places = arrange([card("plan_proposed", ["a", "b"]), card("plan_rejected"), card("plan_proposed", ["c"]), card("accepted", ["c"])]);
    expect(talk(places)).toEqual(["tree ab", "plan_rejected", "tree c"]);
    expect(past(places, [run([])]).size).toBe(1); // the first one folds although the batch is open
  });
  it("a task the operator gave an agent keeps their words and has its own row; doing it again is no second row", () => {
    const mine = { by: "operator", run_id: "d" };
    const places = arrange([card("run_started", [], { run_id: "d", direct: true }), card("tasks_dispatched", ["a"], { ...mine, text: "fix it" }), card("attempt_failed", ["a"]), card("task_failed", ["a"]),
      card("tasks_dispatched", ["a"], { ...mine, again: true, text: "" }), card("tasks_dispatched", ["a"], { ...mine, again: true, text: "and the test" }), card("closing_check", [], { run_id: "d" })]);
    expect(talk(places)).toEqual(["run_started", "tree a", "tasks_dispatched", "closing_check"]);
    expect(places[1]!.tree).toMatchObject({ planned: false, branches: [{ ended: null }] });
  });
  it("two batches are two trees; the older folds once it is over", () => {
    const places = arrange([card("tasks_dispatched", ["a"]), card("run_completed"), card("tasks_dispatched", ["b"], { run_id: "s" })]);
    expect(talk(places)).toEqual(["tree a", "run_completed", "tree b"]);
    const key = places[0]!.tree!.key;
    expect([...past(places, [run([], { status: "COMPLETED" }), run([], { run_id: "s" })])]).toEqual([key]);
    expect(past(places, [run([]), run([], { run_id: "s", status: "COMPLETED" })]).size).toBe(0); // opened again
    expect([...past(places, [])]).toEqual([key]); // both archived
    expect(past(places.slice(0, 2), []).size).toBe(0);
  });
  it("keeps the note of a task no tree knows", () => {
    expect(talk(arrange([card("accepted", ["z"]), card("review_ready", ["z"])]))).toEqual(["accepted", "review_ready"]);
  });
});

describe("what a row says", () => {
  const failed = (no: number, status = "FAILED_VERIFICATION") => card("attempt_failed", ["a"], { attempt_no: no, report_status: status, failed_checks: ["unit"] });
  const one = (cards: FeedCard[], now: Task) => rows(arrange([card("tasks_dispatched", ["a"]), ...cards]), [now])[0]!;
  it("the failure before stays in sight during the retry, and goes once the task is done", () => {
    expect(kept(one([failed(1)], task("a", "RUNNING", { attempt_no: 2 })))).toMatchObject({ kind: "failed", no: 1, checks: ["unit"] });
    expect(kept(one([failed(1), failed(2)], task("a", "QUEUED", { attempt_no: 3 })))).toMatchObject({ no: 2 });
    expect(kept(one([failed(1)], task("a", "ACCEPTED", { attempt_no: 2 })))).toBeNull();
  });
  it("what ended the task is told by its state, not once more", () => {
    const end = card("task_failed", ["a"], { attempt_no: 2 });
    expect(kept(one([failed(1), end], task("a", "FAILED_EXHAUSTED", { attempt_no: 2 })))).toMatchObject({ no: 1 });
    expect(kept(one([{ ...end, attempt_no: 1 }], task("a", "FAILED_EXHAUSTED")))).toBeNull();
  });
  it("a permission that was given is no failure, and only checks fail as checks", () => {
    const row = one([card("permission_granted", ["a"], { level: "full" })], task("a", "RUNNING"));
    expect([kept(row), row.past[0]!.level]).toEqual([null, "full"]);
    expect(one([card("permission_granted", ["a"])], task("a", "RUNNING")).past.map((p) => [p.kind, p.level ?? null])).toEqual([["granted", null]]);
    expect([failed(1), failed(1, "TIMED_OUT"), card("attempt_failed", ["a"])].map((c) => byChecks(one([c], task("a", "QUEUED")).past[0]!))).toEqual([true, false, false]);
  });
  it("a task the snapshot does not hold any more is told from the talk", () => {
    const [a, b, c, d, e] = rows(arrange([card("tasks_dispatched", ["a", "b", "c", "d"]), card("accepted", ["a"]), card("task_failed", ["b"]), card("cancelled", ["c"]),
      { ...card("tasks_dispatched"), tasks: [{ ...line("e"), explore: true }] }, card("explored", ["e"])]));
    expect([a, b, c, d, e].map((r) => r!.now?.is ?? null)).toEqual(["merged", "failed", "gone", null, "kept"]);
  });
});

describe("many tasks", () => {
  const ids = Array.from({ length: 30 }, (_, i) => `t${i}`);
  const many = (status: (i: number) => Partial<Task> & { status: string }) => rows(arrange([card("tasks_dispatched", ids)]), ids.map((id, i) => { const { status: s, ...more } = status(i); return task(id, s, more); }));
  it("stand together when they need no look, in the order of the plan", () => {
    const all = many((i) => (i < 12 ? { status: "ACCEPTED" } : i < 16 ? { status: "RUNNING" } : i === 16 ? { status: "FAILED_EXHAUSTED" } : i === 17 ? { status: "QUEUED", attempt_no: 2 } : { status: "BLOCKED_DEPS" }));
    const put = fold(all, new Set(["t3"]));
    expect([put.done.length, put.shown.map((r) => r.id), put.later.length]).toEqual([11, ["t3", "t12", "t13", "t14", "t15", "t16", "t17"], 12]);
  });
  it("a plan to approve is shown whole, and few tasks never fold", () => {
    expect(fold(many(() => ({ status: "AWAITING_APPROVAL" })), new Set()).shown.length).toBe(30);
    expect(fold(many(() => ({ status: "ACCEPTED" })).slice(0, LIMIT), new Set()).shown.length).toBe(LIMIT);
  });
});

it("counts what is done, who works, what was done again and what waits for the operator", () => {
  const places = arrange([card("tasks_dispatched", ["a", "b", "c", "d", "e"]), card("attempt_failed", ["b"], { attempt_no: 1 })]);
  const tasks = [task("a", "ACCEPTED"), task("b", "RUNNING", { attempt_no: 2 }), task("c", "RUNNING"), task("d", "QUEUED"), task("e", "CANCELLED")];
  const inbox = [ask("permission", "d"), ask("agent_quota", null, { task_ids: ["d"] }), ask("run_paused", null), ask("review", "other", { run_id: "s" }), ask("brain_message", null)];
  const n = count(places[0]!.tree!, rows(places, tasks, inbox), inbox);
  expect(n).toMatchObject({ total: 4, done: 1, merges: true, working: 1, again: 1 });
  expect(n.asks.map((i) => i.kind)).toEqual(["permission", "agent_quota", "run_paused"]);
  const looks = arrange([card("tasks_dispatched", ["q"])]);
  expect(count(looks[0]!.tree!, rows(looks, [task("q", "ACCEPTED", { sandbox_mode: "read-only" })]), []).merges).toBe(false);
});
