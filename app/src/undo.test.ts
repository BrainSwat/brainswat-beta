import { beforeAll, expect, it, vi } from "vitest";
import { changes, isUndone, phase } from "./flow";
import { arrange, count, grown, rowOf } from "./taskTree";
import type { FeedCard, Run, Task, Undo, UndoPlan } from "./types";

vi.hoisted(() => { Object.assign(globalThis, { localStorage: { getItem: () => "zh", setItem: () => undefined }, navigator: { language: "zh" } }); });
let text: typeof import("./undoText");
beforeAll(async () => { text = await import("./undoText"); });

const undo = (more: Partial<Undo> = {}): Undo => ({ undo_id: "u", action: "UNDO", status: "DONE", checked: true, files: [], failed_checks: [], reason: null, helper: null, at: "", ...more });
const task = (id: string, status: string, more: Partial<Task> = {}): Task => ({ task_id: id, run_id: "r", title: id, status, target_agent: "a", attempt_no: 1, updated_at: "", ...more });
const run = (...tasks: Task[]): Run => ({ run_id: "r", title: "", status: "COMPLETED", started_at: "", tasks });
const card = (seq: number, kind: string, ids: string[]): FeedCard => ({ seq, at: `${seq}`, kind, run_id: "r", tasks: ids.map((id) => ({ task_id: id, title: id, target_agent: "a" })) });

it("an undone task is no cancelled one, and is not among the merged ones any more", () => {
  const gone = task("b", "CANCELLED", { undo: undo() });
  expect([isUndone(gone), isUndone(task("c", "CANCELLED")), isUndone(task("d", "ACCEPTED", { undo: undo({ status: "CONFLICT" }) }))]).toEqual([true, false, false]);
  expect(phase(gone).is).toBe("undone");
  expect(changes([run(task("b", "ACCEPTED"))], [run(gone)]).map((c) => c.kind)).toEqual(["undone"]);
  const [place] = arrange([card(1, "tasks_dispatched", ["a", "b"]), card(2, "accepted", ["a", "b"]), card(3, "undone", ["b"])]);
  const rows = place!.tree!.branches.map((one) => rowOf(one, new Map(), []));
  expect(rows.map((row) => row.now!.is)).toEqual(["merged", "undone"]); // told by the talk alone, for a batch of long ago
  expect(count(place!.tree!, rows, [])).toMatchObject({ total: 1, done: 1 });
  const [again] = arrange([card(1, "tasks_dispatched", ["b"]), card(2, "accepted", ["b"]), card(3, "undone", ["b"]), card(4, "restored", ["b"])]);
  expect(again!.tree!.branches[0]!.ended).toBe("ok");
});
it("a finished batch counts what is in it now", () => {
  const done = { ...card(3, "run_completed", []), counts: { accepted: 3, failed: 0, cancelled: 1 } };
  const [undone] = grown([done], true, [{ ...card(4, "undone", []), tasks: undefined, task: { task_id: "b", title: "b", target_agent: "a" } }]);
  expect(undone!.counts).toEqual({ accepted: 2, failed: 0, cancelled: 2, undone: 1 });
  expect(grown([undone!], true, [card(5, "restored", ["b"])])[0]!.counts).toEqual({ accepted: 3, failed: 0, cancelled: 1, undone: 0 });
  expect(grown([done], false, [card(4, "undone", ["b"])])[0]).toBe(done); // the second page of a first reading: counted already
  expect(grown([done], true, [{ ...card(4, "undone", ["x"]), run_id: "other" }])[0]).toBe(done);
});
it("says how an undo stands", () => {
  const word = (status: string, more?: Partial<Undo>) => text.undoWord({ status, ...(more ? { undo: undo(more) } : {}) });
  expect(word("ACCEPTED")).toBeNull();
  expect(word("ACCEPTED", { status: "VERIFYING" })).toBe("正在撤销");
  expect(word("CANCELLED", {})).toBe("已撤销");
  expect(word("CANCELLED", { action: "RESTORE", status: "FAILED" })).toBe("已撤销");
  expect(word("ACCEPTED", { status: "CONFLICT" })).toBe("已合入，没撤成");
  expect(word("ACCEPTED", { status: "CONFLICT", helper: { task_id: "h", status: "RUNNING" } })).toBe("正在让 Agent 去掉");
  expect(word("ACCEPTED", { status: "CONFLICT", helper: { task_id: "h", status: "CANCELLED" } })).toBe("已合入，没撤成");
  expect(text.undoSays(undo({ status: "CONFLICT", files: ["a.py", "b.py"] }))).toContain("（a.py、b.py），没法直接去掉。什么都没变");
  expect(text.undoSays(undo({ status: "FAILED", failed_checks: [{ name: "unit" }] }))).toContain("检查没通过：unit");
});
it("a line offers it until something stands about it, and never for a task that took another one out", () => {
  expect([text.canUndo(task("a", "ACCEPTED")), text.canUndo(task("a", "ACCEPTED", { undo: undo({ status: "FAILED" }) })), text.canUndo(task("undo-12ab34cd-9f00", "ACCEPTED"))]).toEqual([true, false, false]);
});
it("names what builds on it, and what becomes of that", () => {
  const plan = (...states: string[]): UndoPlan => ({ action: "UNDO", available: true, reason: null, checks: true, last: null, dependents: states.map((status, i) => ({ task_id: `${i}`, title: `T${i}`, status })) });
  expect(text.buildsOnIt(plan("ACCEPTED"))).toBe("「T0」是接着它做的。已经做的部分会留着，可能还会用到它的改动。");
  expect(text.buildsOnIt(plan("BLOCKED_DEPS"))).toBe("「T0」是接着它做的。还没开始的要等它重新做好。");
  expect(text.buildsOnIt(plan(...Array(6).fill("ACCEPTED")))).toContain("等 6 个任务是接着它做的");
});
