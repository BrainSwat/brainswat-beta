import { expect, it } from "vitest";
import { LIGHT_EVERY, lastSteps, mayRun, report, stepOf } from "./steps";

const event = (more: object = {}) => JSON.stringify({ event_type: "task.progress", task_id: "a", attempt_no: 1, occurred_at: "2026-12-24T10:00:00Z", summary: "🔧 Read app.py", payload: { stage: "EXECUTING_AGENT" }, ...more });

it("a step is what an agent did, not what its Worker does around it", () => {
  expect(stepOf(event())).toEqual({ task: "a", attempt: 1, text: "🔧 Read app.py", at: "2026-12-24T10:00:00Z" });
  expect([stepOf(event({ payload: { stage: "VERIFYING" } })), stepOf(event({ event_type: "task.accepted" })), stepOf(event({ summary: "" })), stepOf("no json"), stepOf(undefined)]).toEqual([null, null, null, null, null]);
});
it("keeps the last three steps of the attempt in hand", () => {
  for (const [attempt, text] of [[1, "one"], [2, "two"], [2, "three"], [2, "four"], [2, "five"]] as const) report({ task: "b", attempt, text, at: "" });
  expect(lastSteps("b", 2).map((s) => s.text)).toEqual(["three", "four", "five"]);
  expect(lastSteps("b", 1)).toEqual([]);
});
it("a light needs a pause before it runs again", () => {
  expect([mayRun(0, 1e9), mayRun(1000, 1000 + LIGHT_EVERY - 1), mayRun(1000, 1000 + LIGHT_EVERY)]).toEqual([true, false, true]);
});
