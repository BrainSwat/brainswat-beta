import { expect, it } from "vitest";
import { drop, edgeOf, joint, link, nearest, pairs, pullPath, relink, stranded, unlink } from "./links";
import type { Edge, Entity, StudioState, Task } from "./types";

const state = () => ({ inventory: { agents: [], envs: [], projects: [{ id: "dir", kind: "project", name: "shop", project_id: "shop" }] }, project_canvas: { shop: "c" },
  canvases: [{ id: "c", name: "shop", cards: ["brain", "hand", "dir"].map((id) => ({ entity_id: id, kind: id === "dir" ? "project" : "agent", x: 0, y: 0 })), edges: [] }] }) as unknown as StudioState;

it("a line is made, changed and taken away; giving work goes one way only", () => {
  const s = state();
  link(s, "shop", "brain", "hand", "delegate");
  link(s, "shop", "hand", "dir", "worktree-rw");
  expect(s.canvases[0]!.edges.map((e) => [e.source, e.target, e.permission, e.direction])).toEqual([["brain", "hand", "delegate", "directed"], ["hand", "dir", "worktree-rw", "bidirectional"]]);
  link(s, "shop", "hand", "dir", "read-only");
  expect(edgeOf(s, "shop", "dir", "hand")).toMatchObject({ id: "edge-hand-dir", permission: "read-only" });
  link(s, "shop", "hand", "brain", null);
  expect(s.canvases[0]!.edges).toHaveLength(1);
  drop(s, "shop", "hand");
  expect([s.canvases[0]!.edges, s.canvases[0]!.cards.length]).toEqual([[], 2]);
});

const card = (id: string, kind = "agent"): Entity => ({ id, kind, name: id, ...(kind === "project" ? { project_id: "shop" } : kind === "agent" ? { agent_id: id, brain_id: `b-${id}` } : {}) });
const [brain, second, hand, other, dir, box] = [card("brain"), card("second"), card("hand"), card("other"), card("dir", "project"), card("box", "env")];
const plan = new Set(["brain", "second"]);

it("a line is written from who acts, whichever way it was drawn", () => {
  const made = (a: Entity, b: Entity) => joint([], a, b, plan);
  for (const [a, b] of [[brain, hand], [hand, brain]] as const) expect(made(a, b)).toEqual({ from: "brain", to: "hand", permission: "delegate" });
  for (const [a, b] of [[hand, dir], [dir, hand]] as const) expect(made(a, b)).toEqual({ from: "hand", to: "dir", permission: "worktree-rw" });
  for (const [a, b] of [[hand, box], [box, hand]] as const) expect(made(a, b)).toEqual({ from: "hand", to: "box", permission: "inspect-only" });
  expect(made(second, brain)).toEqual({ from: "second", to: "brain", permission: "delegate" }); // both plan: from where it was begun
  expect([made(hand, other), made(dir, box), made(hand, hand)]).toEqual(["agents", "places", null]);
});
it("two planners have a line each; any other pair has one", () => {
  const s = state();
  link(s, "shop", "brain", "hand", "delegate"); // here both plan
  const both = new Set(["brain", "hand"]);
  const edges = () => s.canvases[0]!.edges;
  expect(joint(edges(), brain, hand, both)).toBe("there");
  expect(joint(edges(), hand, brain, both)).toEqual({ from: "hand", to: "brain", permission: "delegate" });
  link(s, "shop", "hand", "brain", "delegate");
  expect(edges().map((e) => e.source)).toEqual(["brain", "hand"]);
  expect([joint(edges(), hand, brain, both), pairs(edges()).length]).toEqual(["there", 1]);
  unlink(s, "shop", "edge-brain-hand");
  expect(edges().map((e) => e.source)).toEqual(["hand"]);
  expect(joint([{ id: "old", source: "brain", target: "hand", permission: "peer" }], brain, hand, both)).toBe("there"); // never written over
  expect(joint([{ id: "old", source: "brain", target: "hand", permission: "delegate", direction: "bidirectional" }], hand, brain, both)).toBe("there");
});
it("a line that was cut comes back as it was, once, and not without its cards", () => {
  const s = state();
  const old: Edge = { id: "x", source: "dir", target: "hand", permission: "read-write", direction: "directed", note: "mine" };
  relink(s, "shop", old); relink(s, "shop", old);
  expect(s.canvases[0]!.edges).toEqual([old]);
  unlink(s, "shop", "x"); drop(s, "shop", "hand"); relink(s, "shop", old);
  expect(s.canvases[0]!.edges).toEqual([]);
});
it("what is left without a way on when a line is cut", () => {
  const task = (task_id: string, status: string, dispatcher = "b-brain", target_agent = "hand") => ({ task_id, status, dispatcher, target_agent }) as Task;
  const tasks = [task("a", "RUNNING"), task("b", "QUEUED"), task("c", "ACCEPTED"), task("d", "BLOCKED_DEPS", "b-second"), task("e", "QUEUED", "b-brain", "other")];
  const left = (permission: string, from: Entity, to: Entity) => stranded({ id: "", source: from.id, target: to.id, permission }, from, to, "shop", tasks).map((t) => t.task_id);
  expect(left("worktree-rw", hand, dir)).toEqual(["a", "b", "d"]);
  expect(left("delegate", brain, hand)).toEqual(["b"]);
  expect(left("exec", hand, box)).toEqual([]);
});
it("the line that is pulled leaves the card where the pointer is, and a click finds its place on a line", () => {
  const b = { x: 0, y: 0, w: 100, h: 60 };
  expect(pullPath(b, { x: 200, y: 90 })).toMatch(/^M100 30C.* 200 90$/);
  expect(pullPath(b, { x: -80, y: 0 })).toMatch(/^M0 30C/);
  expect(pullPath(b, { x: 50, y: 200 })).toMatch(/^M50 60C/);
  expect(pullPath(b, { x: 50, y: -90 })).toMatch(/^M50 0C/);
  expect(nearest("M0 0C50 0 50 0 100 0", { x: 100, y: 9 })).toBe(1);
  expect(nearest("M0 0C50 0 50 0 100 0", { x: 50, y: 9 })).toBe(0.5);
});
