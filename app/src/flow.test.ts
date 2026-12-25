import { describe, expect, it } from "vitest";
import { agentNow, asksBack, batch, changes, envLine, inStep, isReviewed, newlyAsked, otherLine, phase, planning, plannerLine, projectLine, worksFor } from "./flow";
import type { Brain, InboxItem, Run, Snapshot, Task } from "./types";

const task = (id: string, status: string, more: Partial<Task> = {}): Task => ({
  task_id: id, run_id: "r", title: id, status, target_agent: "x", attempt_no: 1, updated_at: "2026-12-24T10:00:00Z", dispatcher: "p", ...more,
});
const run = (tasks: Task[], more: Partial<Run> = {}): Run => ({ run_id: "r", title: "r", status: "ACTIVE", started_at: "2026-12-24T09:00:00Z", owner_brain_id: "p", tasks, ...more });
const ask = (kind: string, id: string | null, more: Partial<InboxItem> = {}): InboxItem => ({ kind, run_id: "r", task_id: id, actions: [], ...more });
const report = (status: string, name = "unit") => ({ report_status: status, summary: null, results: [{ name, passed: status === "SUCCESS" }] });
const planner = (about?: string[], project: string | null = "shop", started_at = "2026-12-24T10:05:00Z"): Brain => ({
  brain_id: "p", lease_holder: about ? "d" : null, turn: about ? { project_id: project, about, started_at, step: null } : null,
} as unknown as Brain);
const kinds = (before: Run[], after: Run[]) => changes(before, after).map((c) => `${c.kind} ${c.task?.task_id ?? c.run.run_id}`);

it("a batch without tasks waits for the user's words once its orchestrator has spoken", () => {
  const brain = (rests_since: string | null) => [{ ...planner(), rests_since } as unknown as Brain];
  expect(asksBack(run([]), brain("2026-12-24T09:00:20Z"))).toBe(true);
  expect(asksBack(run([]), brain("2026-12-24T08:59:00Z"))).toBe(false); // from before this batch
  expect(asksBack(run([]), brain(null))).toBe(false);
  expect(asksBack(run([]), [])).toBe(false);
  expect(asksBack(run([task("a", "QUEUED")]), brain("2026-12-24T09:00:20Z"))).toBe(false);
});

describe("where a task stands", () => {
  it("follows the Worker's stage while it runs", () => {
    const at = (stage: string | null, progress?: Task["progress"]) => { const p = phase(task("a", "RUNNING", { stage, progress })); return [p.is, p.step, p.mood]; };
    expect(at("PREPARING_WORKTREE")).toEqual(["taken", 0, "run"]);
    expect(at("EXECUTING_AGENT")).toEqual(["work", 1, "run"]);
    expect(at("EXECUTING_AGENT", { env_wait: { env_id: "e" } })).toEqual(["env", 1, "hold"]);
    expect(at("VERIFYING")).toEqual(["check", 2, "run"]);
    expect(at("PUSHING")).toEqual(["handin", 3, "run"]);
    expect(at(null)).toEqual(["work", 1, "run"]);
  });
  it("tells what waits for the operator from what waits for the orchestrator or for time", () => {
    expect(phase(task("a", "IN_REVIEW"))).toMatchObject({ is: "review", mood: "review", mine: false });
    expect(phase(task("a", "IN_REVIEW"), [ask("review", "a")])).toMatchObject({ mood: "you", mine: true });
    expect(phase(task("a", "NEEDS_DECISION"))).toMatchObject({ is: "asks", mood: "review" });
    const permission = task("a", "QUEUED", { waiting: { reason: "permission" } });
    expect(phase(permission, [ask("permission", "a")])).toMatchObject({ is: "permission", step: -1, mood: "you" });
    const quota = task("a", "QUEUED", { waiting: { reason: "quota", resets_at: "2026-12-24T12:00:00Z" } });
    expect(phase(quota)).toMatchObject({ is: "quota", mood: "hold" });
    expect(phase(quota, [ask("agent_quota", "b", { task_ids: ["b", "a"] })])).toMatchObject({ is: "quota", mood: "you" });
    expect(phase(task("a", "QUEUED", { waiting: { reason: "agent_busy" } }))).toMatchObject({ is: "busy", mood: "rest" });
    expect(phase(task("a", "QUEUED", { waiting: { reason: "balance" } }))).toMatchObject({ is: "balance", mood: "hold" });
    expect(phase(task("a", "BLOCKED_DEPS", { waiting: { reason: "dependencies" } }))).toMatchObject({ is: "deps", mood: "rest" });
    expect(phase(task("a", "RUNNING", { progress: { stalled: true } }))).toMatchObject({ is: "quiet", mood: "hold" });
  });
  it("stops at the step that failed", () => {
    expect(phase(task("a", "FAILED_EXHAUSTED", { verification: report("FAILED_VERIFICATION") }))).toMatchObject({ is: "failed", step: 2, mood: "bad" });
    expect(phase(task("a", "FAILED_EXHAUSTED", { verification: report("FAILED_EXECUTOR") })).step).toBe(1);
    expect(phase(task("a", "NEEDS_DECISION", { verification: report("BLOCKED_NEEDS_DECISION") })).step).toBe(1);
    expect(phase(task("a", "MERGE_CONFLICT", { verification: report("SUCCESS") })).step).toBe(4);
  });
  it("never calls an exploration or a read-only task merged", () => {
    expect(phase(task("a", "ACCEPTED")).is).toBe("merged");
    for (const more of [{ explore: true }, { sandbox_mode: "read-only" }, { task_type: "REVIEW" }]) expect(phase(task("a", "ACCEPTED", more)).is).toBe("kept");
  });
});

describe("what a card tells about", () => {
  it("the most telling of an agent's two tasks, and counts the other", () => {
    const two = [run([task("a", "RUNNING"), task("b", "QUEUED"), task("c", "IN_REVIEW"), task("d", "RUNNING")])];
    const now = agentNow("x", two, []);
    expect(now.main!.task.task_id).toBe("a");
    expect(now.others).toEqual({ going: 1, reviewed: 1, waiting: 1, stopped: 0 });
    expect(agentNow("x", two, [ask("review", "c")]).main!.task.task_id).toBe("c");
  });
  it("stays with the task planned first when both are at work, whatever step they are in", () => {
    const at = (a: string, b: string) => agentNow("x", [run([task("a", "RUNNING", { stage: a }), task("b", "RUNNING", { stage: b })])], []).main!.task.task_id;
    expect([at("EXECUTING_AGENT", "VERIFYING"), at("VERIFYING", "EXECUTING_AGENT")]).toEqual(["a", "a"]);
  });
  it("the task its button settles, also from a batch that has ended", () => {
    const old = run([task("z", "FAILED_EXHAUSTED")], { run_id: "old", status: "COMPLETED" });
    expect(agentNow("x", [run([task("a", "RUNNING")]), old], [ask("failed_exhausted", "z")], "z").main!.task.task_id).toBe("z");
  });
  it("nothing once its tasks are merged, cancelled or belong to a stopped batch", () => {
    expect(agentNow("x", [run([task("a", "ACCEPTED"), task("b", "CANCELLED")])], []).main).toBeNull();
    expect(agentNow("x", [run([task("a", "IN_REVIEW")], { status: "ABORTED" })], []).main).toBeNull();
  });
});

describe("an orchestrator's turn", () => {
  it("says what it is for only while it runs, and not for another project", () => {
    expect(planning(planner(), "shop")).toBeNull();
    expect(planning(planner(["run.planning_requested"]), "shop")).toBe("plan");
    expect(planning(planner(["task.submitted"]), "shop")).toBe("review");
    expect(planning(planner(["brain.message", "task.submitted"]), "shop")).toBe("talk");
    expect(planning(planner(["run.completed"]), "shop")).toBe("wrap");
    expect(planning(planner(["run.completed", "task.failed_exhausted"]), "shop")).toBe("solve");
    expect(planning(planner(["task.submitted"], "other"), "shop")).toBe("elsewhere");
  });
  it("reviews what came in before it began", () => {
    expect(isReviewed(task("a", "IN_REVIEW"), planner(["task.submitted"]), "shop")).toBe(true);
    expect(isReviewed(task("a", "IN_REVIEW", { updated_at: "2026-12-24T10:06:00Z" }), planner(["task.submitted"]), "shop")).toBe(false);
    expect(isReviewed(task("a", "IN_REVIEW"), planner(), "shop")).toBe(false);
  });
});

describe("lines", () => {
  const line = (tasks: Task[], inbox: InboxItem[] = [], hasPlanner = true) => projectLine("x", [run(tasks)], inbox, hasPlanner);
  const given = (tasks: Task[], inbox: InboxItem[] = [], brain = planner()) => plannerLine(brain, "x", "shop", [run(tasks)], inbox);
  it("rest when nothing is on its way", () => {
    for (const status of ["QUEUED", "BLOCKED_DEPS", "ACCEPTED", "CANCELLED"]) expect(line([task("a", status)]).is).toBe("rest");
    expect(given([task("a", "QUEUED"), task("b", "RUNNING")]).is).toBe("rest");
  });
  it("say work, checks and merging, and how many", () => {
    expect(line([task("a", "RUNNING"), task("b", "LEASED")])).toEqual({ is: "work", n: 2 });
    expect(line([task("a", "RUNNING"), task("b", "RUNNING", { stage: "VERIFYING" })])).toEqual({ is: "check", n: 1 });
    expect(line([task("a", "MERGE_VERIFYING"), task("b", "RUNNING", { stage: "VERIFYING" })])).toEqual({ is: "merge", n: 1 });
  });
  it("what waits for the operator comes before everything else", () => {
    expect(line([task("a", "RUNNING"), task("b", "IN_REVIEW"), task("c", "FAILED_EXHAUSTED")], [ask("review", "b")]).is).toBe("you");
    expect(line([task("a", "RUNNING"), task("c", "FAILED_EXHAUSTED")]).is).toBe("bad");
  });
  it("a permission wait stands on the orchestrator's line, for the task never set out", () => {
    const waits = [task("a", "QUEUED", { waiting: { reason: "permission" } })];
    expect(given(waits, [ask("permission", "a")])).toEqual({ is: "you", n: 1 });
    expect(line(waits, [ask("permission", "a")]).is).toBe("rest");
    expect(line(waits, [ask("permission", "a")], false).is).toBe("you");
  });
  it("a quota wait holds", () => {
    expect(given([task("a", "QUEUED", { waiting: { reason: "quota" } })])).toEqual({ is: "hold", n: 1 });
  });
  it("what was handed in goes back to the orchestrator, which reviews it only in a turn of its own", () => {
    const back = [task("a", "IN_REVIEW")];
    expect(given(back)).toEqual({ is: "review", n: 1, back: true });
    expect(given(back, [], planner(["task.submitted"]))).toEqual({ is: "reviewing", n: 1, back: true });
    expect(given(back, [], planner(["task.submitted"], "other")).is).toBe("review");
    expect(line(back).is).toBe("rest");
    expect(line(back, [], false).is).toBe("review");
  });
  it("another orchestrator's line stays out of it", () => {
    const other = { ...planner(), brain_id: "q" } as Brain;
    expect(plannerLine(other, "x", "shop", [run([task("a", "IN_REVIEW")])], []).is).toBe("rest");
  });
  it("an environment's line runs only while its lock is held", () => {
    expect(envLine("x", "e", undefined).is).toBe("rest");
    expect(envLine("x", "e", { e: { holders: [{ agent_id: "x" }], waiting: [] } })).toEqual({ is: "work", n: 1 });
    expect(envLine("x", "e", { e: { holders: [{ agent_id: "y" }], waiting: [{ agent_id: "x" }] } }).is).toBe("hold");
  });
  it("an agent on two projects: at rest here, at work on the line to the other one, and it says for whom", () => {
    const snap = { projects: [{ project_id: "blog", name: "Blog" }], snapshot: { working_elsewhere: { x: ["blog", "gone"] } } } as unknown as Snapshot;
    expect(line([task("a", "ACCEPTED")]).is).toBe("rest");
    expect([otherLine("x", "blog", snap).is, otherLine("x", "shop2", snap).is, otherLine("y", "blog", snap).is]).toEqual(["work", "rest", "rest"]);
    expect([worksFor("x", snap), worksFor("y", snap)]).toEqual([["Blog", "gone"], []]);
    expect(agentNow("x", [run([task("a", "ACCEPTED")])], []).main).toBeNull();
  });
  it("tasks of a stopped batch move nothing", () => {
    expect(projectLine("x", [run([task("a", "RUNNING")], { status: "ABORTED" })], [], true).is).toBe("rest");
  });
});

describe("the batch", () => {
  it("counts what is done, one that merges nothing too, and names the newest merge", () => {
    const old = run([task("z", "ACCEPTED", { updated_at: "2026-12-24T08:00:00Z" })], { run_id: "old", status: "COMPLETED", usage: { output_tokens: 1000 } });
    const now = run([
      task("api", "ACCEPTED", { updated_at: "2026-12-24T10:00:00Z" }), task("web", "RUNNING", { stage: "VERIFYING", target_agent: "y" }),
      task("notes", "ACCEPTED", { explore: true, updated_at: "2026-12-24T10:09:00Z" }), task("no", "CANCELLED"),
    ], { usage: { input_tokens: 10, output_tokens: 5 }, brain_usage: { output_tokens: 7 } });
    const b = batch([now, old], []);
    expect([b.done, b.tasks.length, b.working, b.tokens]).toEqual([2, 3, 1, 22]);
    expect([b.last?.task_id, b.checking.map((t) => t.task_id)]).toEqual(["api", ["web"]]);
    expect(batch([old], []).last?.task_id).toBe("z");
  });
  it("knows a pause and the closing check", () => {
    expect(batch([run([], { status: "PAUSED_CIRCUIT_OPEN" })], []).paused).toBe(true);
    expect(batch([run([], { status: "VERIFYING" })], []).closing).toBe(true);
  });
});

describe("what changed between two readings", () => {
  const step = (from: Partial<Task> & { status: string }, to: Partial<Task> & { status: string }) => kinds([run([task("a", from.status, from)])], [run([task("a", to.status, to)])]);
  it("nothing, when nothing did", () => {
    expect(step({ status: "RUNNING" }, { status: "RUNNING", stage: "VERIFYING" })).toEqual([]);
    expect(step({ status: "LEASED" }, { status: "RUNNING" })).toEqual([]);
    expect(step({ status: "BLOCKED_DEPS" }, { status: "QUEUED" })).toEqual([]);
  });
  it("a task that waited for others is handed over when its agent takes it", () => {
    expect(step({ status: "BLOCKED_DEPS" }, { status: "LEASED" })).toEqual(["handover a"]);
    expect(kinds([run([])], [run([task("a", "QUEUED"), task("b", "RUNNING")])])).toEqual(["handover b"]);
  });
  it("only the last step, when readings were missed", () => {
    expect(step({ status: "QUEUED" }, { status: "IN_REVIEW" })).toEqual(["handin a"]);
    expect(step({ status: "RUNNING" }, { status: "ACCEPTED" })).toEqual(["merged a"]);
    expect(step({ status: "QUEUED" }, { status: "RUNNING", attempt_no: 2 })).toEqual([]);
  });
  it("a retry after failed checks, and a task sent back, are two things", () => {
    expect(step({ status: "RUNNING" }, { status: "QUEUED", attempt_no: 2, verification: report("FAILED_VERIFICATION") })).toEqual(["retry a"]);
    expect(step({ status: "RUNNING" }, { status: "QUEUED", attempt_no: 2, verification: report("SUCCESS") })).toEqual([]); // it goes on with what the operator said
    expect(step({ status: "IN_REVIEW" }, { status: "QUEUED", attempt_no: 2, verification: report("SUCCESS") })).toEqual(["back a"]);
    expect(step({ status: "QUEUED", attempt_no: 2 }, { status: "RUNNING", attempt_no: 2 })).toEqual([]);
    expect(step({ status: "RUNNING" }, { status: "FAILED_EXHAUSTED" })).toEqual(["failed a"]);
  });
  it("checks that send an agent back to work within its attempt are told each time", () => {
    const round = (stage: string, fix_round?: number) => ({ status: "RUNNING", stage, progress: { fix_round } });
    expect(step(round("VERIFYING"), round("EXECUTING_AGENT", 1))).toEqual(["retry a"]);
    expect(step(round("EXECUTING_AGENT", 1), round("VERIFYING", 1))).toEqual([]);
    expect(step(round("VERIFYING", 1), round("EXECUTING_AGENT", 2))).toEqual(["retry a"]);
    expect(step(round("VERIFYING", 1), { status: "IN_REVIEW" })).toEqual(["handin a"]);
  });
  it("an accepted exploration arrives nowhere", () => {
    expect(step({ status: "IN_REVIEW", explore: true }, { status: "ACCEPTED", explore: true })).toEqual(["kept a"]);
  });
  it("one task cancelled is said; a stopped batch is said once", () => {
    const three = (status: string) => ["a", "b", "c"].map((id) => task(id, status));
    expect(step({ status: "RUNNING" }, { status: "CANCELLED" })).toEqual(["cancelled a"]);
    expect(kinds([run(three("RUNNING"))], [run(three("CANCELLED"), { status: "ABORTED" })])).toEqual(["batchStopped r"]);
    expect(kinds([run(three("RUNNING"))], [run(three("RUNNING"), { status: "PAUSED_CIRCUIT_OPEN" })])).toEqual(["batchPaused r"]);
    expect(kinds([run([task("a", "MERGE_VERIFYING")])], [run([task("a", "ACCEPTED")], { status: "COMPLETED" })])).toEqual(["merged a", "batchDone r"]);
  });
  it("tasks that were there before the page knew them are not news", () => {
    expect(kinds([], [run([task("a", "ACCEPTED"), task("b", "IN_REVIEW"), task("c", "FAILED_EXHAUSTED")])])).toEqual([]);
  });
  it("readings far apart are not compared", () => {
    expect([inStep(0, 10_300), inStep(0, 60_000)]).toEqual([true, false]);
  });
  it("only a new request is new", () => {
    const [a, b] = [ask("review", "a"), ask("permission", "b")];
    expect(newlyAsked([a], [{ ...a }, b])).toEqual([b]);
  });
});
