import { beforeAll, describe, expect, it, vi } from "vitest";
import type { Run, TaskDetail } from "./types";

vi.hoisted(() => {
  Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
});
let talk: typeof import("./taskTalk");
beforeAll(async () => { talk = await import("./taskTalk"); });

const event = (id: number, event_type: string, actor: string, attempt_no: number | null = null, payload = {}) =>
  ({ event_id: String(id), event_type, occurred_at: `2026-12-24T00:00:0${id}Z`, actor: { id: actor }, attempt_no, payload });

describe("a task as a conversation", () => {
  it("puts requests, reports and decisions in the order they happened", () => {
    const detail = {
      task: { spec: { objective: { summary: "Add a page\n\n## Amendment (2026-12-24)\nand a link" } } },
      attempts: [2, 1].map((attempt_no) => ({ attempt_no, agent_id: "a", report: { summary: `try ${attempt_no}` } })),
      logs: [],
      events: [
        event(1, "task.created", "operator"), event(2, "task.spec_amended", "studio", 1, { objective_append: true }),
        event(3, "task.leased", "node", 1, { agent_id: "a" }), event(4, "task.submitted", "a", 1),
        event(5, "task.rejected", "planner", 1, { feedback: "Add a test" }), event(6, "task.submitted", "a", 2),
        event(7, "task.accepted", "operator", 2),
      ],
    } as unknown as TaskDetail;
    const seen = talk.timeline(detail, (id) => id).map((e) =>
      e.kind === "said" ? `${e.mine ? "me" : "planner"}: ${e.text}` : e.kind === "report" ? e.attempt.report!.summary : e.steps.map((s) => s.text).join(" | "));
    expect(seen).toEqual(["me: Add a page", "me: and a link", "a started attempt 1", "try 1", "Finished, waiting for review",
      "planner: Add a test", "try 2", "Finished, waiting for review | You approved it; it is merged"]);
  });

  it("shows only the operator's own words of a retry, and the request when its event is no longer sent", () => {
    const detail = {
      task: { spec: { objective: { summary: "Add a page" } } }, attempts: [], logs: [],
      events: [event(1, "task.created", "operator", 2, { feedback: "Previous attempt status: TIMED_OUT", said: "" }),
        event(2, "task.created", "operator", 3, { feedback: "Use the new API", said: "Use the new API" })],
    } as unknown as TaskDetail;
    expect(talk.timeline(detail, (id) => id).flatMap((e) => (e.kind === "said" ? [[e.mine, e.text]] : []))).toEqual([[false, "Add a page"], [true, "Use the new API"]]);
  });

  it("shows each later wish once and whole, in its own place", () => {
    const long = "x".repeat(400);
    const detail = {
      task: { spec: { objective: { summary: `Add a page\n\n## Amendment (2026-12-24)\n${long}\n\n## Amendment (2026-12-24)\nand a link` } } },
      attempts: [], logs: [],
      events: [event(1, "task.created", "operator"), event(2, "task.created", "studio", 2, { message: long.slice(0, 300), objective_append: true }),
        event(3, "task.spec_amended", "studio", 2, { objective_append: true })],
    } as unknown as TaskDetail;
    const said = () => talk.timeline(detail, (id) => id).flatMap((e) => (e.kind === "said" ? [e.text] : []));
    expect(said()).toEqual(["Add a page", long, "and a link"]);
    detail.events.shift();
    expect(said()).toEqual([`Add a page\n\n${long}\n\nand a link`]);
  });

  it("knows the task a follow-up goes on from", () => {
    expect(talk.asked("Make it blue\n\n(Derived follow-up from accepted task `t-1`: Add a page)")).toEqual({ text: "Make it blue", added: [], from: "t-1" });
  });

  it("sends a message where the task's state can take it, and says so when nothing can", () => {
    const how = (status: string, run = false, closed = false) => talk.nextStep(status, { run, closed }).how;
    expect(["QUEUED", "BLOCKED_DEPS"].map((s) => how(s))).toEqual(["add", "add"]);
    expect(["IN_REVIEW", "NEEDS_DECISION", "FAILED_EXHAUSTED", "CANCELLED", "DROPPED", "ACCEPTED"].map((s) => how(s))).toEqual(Array(6).fill("continue"));
    expect(how("MERGE_CONFLICT")).toBe("retry");
    expect(["LEASED", "RUNNING", "MERGE_VERIFYING", "AWAITING_APPROVAL"].map((s) => how(s))).toEqual(["note", "note", null, null]);
    expect(["RUNNING", "QUEUED", "IN_REVIEW", "FAILED_EXHAUSTED"].map((s) => talk.noteState(s).held)).toEqual([false, false, true, true]);
    expect([how("CANCELLED", true), how("ACCEPTED", true), how("ACCEPTED", false, true)]).toEqual([null, "continue", null]);
  });

  it("only another open batch of the same conversation is in the way", () => {
    const runs = [{ run_id: "old", status: "COMPLETED" }, { run_id: "new", status: "ACTIVE" }] as Run[];
    expect(talk.anotherOpen(runs, ["old", "new"], "old", ["ACTIVE"])).toBe(true);
    expect(talk.anotherOpen(runs, ["old", "new"], "new", ["ACTIVE"])).toBe(false);
    expect(talk.anotherOpen(runs, ["old"], "old", ["ACTIVE"])).toBe(false);
  });
});

it("a title inside a sentence", () => {
  expect(["[续] 修好登录。", "加一个 remove(index) 方法", "。"].map(talk.plainTitle)).toEqual(["修好登录", "加一个 remove(index) 方法", "。"]);
});
