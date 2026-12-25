import { beforeAll, expect, it, vi } from "vitest";
import type { Entity, Worker } from "./types";

vi.hoisted(() => {
  const store = { getItem: (k: string) => (k === "bswat-lang" ? "en" : null), setItem: () => {}, removeItem: () => {} };
  Object.assign(globalThis, { localStorage: store, sessionStorage: store, navigator: { language: "en", userAgent: "", platform: "" }, document: { documentElement: { dataset: {} } }, location: {} });
});
let who: typeof import("./NoPlanner").plannersToBe;
beforeAll(async () => { who = (await import("./NoPlanner")).plannersToBe; });
const agent = (id: string, type = "") => ({ id, kind: "agent", name: id, provider: { type } }) as unknown as Entity;
const worker = (agent_id: string, executor_type: string, code?: string) => ({ agent_id, executor_type, no_planner: code ? { code, text: "It is not signed in." } : null }) as unknown as Worker;

it("a project without an orchestrator says what is missing, and who could plan at once", () => {
  expect(who([], [])).toMatchObject({ can: [], known: false, text: expect.stringContaining("before there is an agent") });
  const two = [agent("codex"), agent("open")];
  expect(who(two, [worker("codex", "codex"), worker("open", "acp", "cannot_plan")])).toMatchObject({ can: [two[0]], known: false });
  expect(who(two, [worker("codex", "codex", "planner_signed_out"), worker("open", "acp", "cannot_plan")])).toMatchObject({ can: [], known: false, text: expect.stringContaining("codex: It is not signed in.") });
  expect(who([agent("open")], [worker("open", "acp", "cannot_plan")])).toMatchObject({ can: [], known: true });
  expect(who([agent("far")], [worker("far", "agy", "cannot_plan_elsewhere")])).toMatchObject({ can: [], known: true }); // it never will for this computer
  expect(who([agent("codex", "codex")], [])).toMatchObject({ can: [{ id: "codex" }] }); // nothing is known of it yet: the server says why not
});
