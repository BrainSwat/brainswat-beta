// The lines of a project's canvas as data: who may do what. No React.
import { pointOn, type Box } from "./sequence";
import type { Canvas, Edge, Entity, StudioState, Task } from "./types";

export function canvasOf(state: StudioState, projectId: string): Canvas | null {
  const holds = (canvas: Canvas) => canvas.cards.some(
    (card) => card.kind === "project" && entityOf(state, card.entity_id)?.project_id === projectId,
  );
  const governing = state.project_canvas?.[projectId];
  return state.canvases.find((c) => c.id === governing) ?? state.canvases.find(holds) ?? null;
}

export function entityOf(state: StudioState, id: string): Entity | undefined {
  for (const list of Object.values(state.inventory)) {
    const found = Array.isArray(list) ? list.find((entity) => entity.id === id) : undefined;
    if (found) return found;
  }
  return undefined;
}

const joins = (e: Edge, a: string, b: string) => (e.source === a && e.target === b) || (e.source === b && e.target === a);

export const edgeOf = (state: StudioState, projectId: string, a: string, b: string): Edge | undefined =>
  canvasOf(state, projectId)?.edges.find((e) => joins(e, a, b));

/** Makes, changes or (`null`) takes away the line between two cards. Giving work goes one way, from the planner to the agent:
 *  the server reads a line for it that goes both ways as the right to do so in both. Two planners may each have one to the other. */
export function link(state: StudioState, projectId: string, from: string, to: string, permission: string | null): void {
  const canvas = canvasOf(state, projectId)!;
  const same = (e: Edge) => (permission === "delegate" && e.permission === "delegate" && e.direction === "directed" ? e.source === from && e.target === to : joins(e, from, to));
  const old = canvas.edges.find(same);
  canvas.edges = canvas.edges.filter((e) => !same(e));
  if (permission) canvas.edges.push({ ...(old ?? { id: `edge-${from}-${to}`, note: "" }), source: from, target: to, direction: permission === "delegate" ? "directed" : "bidirectional", permission });
}

/** Takes a card off a project's canvas, with its lines. */
export function drop(state: StudioState, projectId: string, id: string): void {
  const canvas = canvasOf(state, projectId)!;
  canvas.cards = canvas.cards.filter((c) => c.entity_id !== id);
  canvas.edges = canvas.edges.filter((e) => e.source !== id && e.target !== id);
}

/** Takes one line away. */
export function unlink(state: StudioState, projectId: string, id: string): void {
  const canvas = canvasOf(state, projectId);
  if (canvas) canvas.edges = canvas.edges.filter((e) => e.id !== id);
}

/** Puts a line back as it was, unless one of its cards is gone or another took its place meanwhile. */
export function relink(state: StudioState, projectId: string, edge: Edge): void {
  const canvas = canvasOf(state, projectId);
  const on = (id: string) => canvas?.cards.some((c) => c.entity_id === id);
  if (canvas && on(edge.source) && on(edge.target) && !canvas.edges.some((e) => e.id === edge.id || (e.source === edge.source && e.target === edge.target))) canvas.edges.push(edge);
}

/** The lines of a canvas by the two cards they join: two planners that give each other work have two, drawn as one. */
export function pairs(edges: Edge[]): Edge[][] {
  const found = new Map<string, Edge[]>();
  for (const e of edges) { const key = pairOf(e.source, e.target); found.set(key, [...found.get(key) ?? [], e]); }
  return [...found.values()];
}
export const pairOf = (a: string, b: string): string => [a, b].sort().join(" ");

/** What drawing a line from one card to another makes: the line, always written from who acts; `there`: they are connected;
 *  or why there is no such line: `agents`, neither of them plans; `places`, neither of them is an agent. */
export type Joint = { from: string; to: string; permission: string } | "there" | "agents" | "places" | null;
export function joint(edges: Edge[], a: Entity, b: Entity, planners: ReadonlySet<string>): Joint {
  if (a.id === b.id) return null;
  const lines = edges.filter((e) => joins(e, a.id, b.id));
  if (a.kind === "agent" && b.kind === "agent") {
    const [from, to] = planners.has(a.id) || !planners.has(b.id) ? [a, b] : [b, a];
    const other = (e: Edge) => e.permission === "delegate" && e.direction === "directed" && e.source === to.id; // the other planner's own
    if (!lines.every(other)) return "there";
    return planners.has(from.id) ? { from: from.id, to: to.id, permission: "delegate" } : lines.length ? "there" : "agents";
  }
  if (lines.length) return "there";
  if (a.kind !== "agent" && b.kind !== "agent") return "places";
  const [agent, place] = a.kind === "agent" ? [a, b] : [b, a];
  return { from: agent.id, to: place.id, permission: place.kind === "project" ? "worktree-rw" : "inspect-only" };
}

const WAITING = ["QUEUED", "BLOCKED_DEPS", "AWAITING_APPROVAL"];
/** The tasks that cutting a line leaves without a way on: the agent's unfinished ones when it is the one to the project, those it
 *  has not begun when it is the line of the planner that gave them. The server holds both back from then on. */
export function stranded(edge: Edge, from: Entity, to: Entity, projectId: string, tasks: Task[]): Task[] {
  const by = (agent: Entity) => tasks.filter((t) => t.target_agent === (agent.agent_id ?? agent.id));
  if (to.kind === "project") return to.project_id === projectId ? by(from).filter((t) => [...WAITING, "LEASED", "RUNNING"].includes(t.status)) : [];
  return edge.permission === "delegate" ? by(to).filter((t) => WAITING.includes(t.status) && t.dispatcher === from.brain_id) : [];
}

/** A line on its way from a card to the pointer. It leaves the card on the side where the pointer is. */
export function pullPath(b: Box, to: { x: number; y: number }): string {
  const side = to.x > b.x + b.w ? 1 : to.x < b.x ? -1 : 0;
  const from = side ? { x: b.x + (side > 0 ? b.w : 0), y: b.y + b.h / 2 } : { x: b.x + b.w / 2, y: b.y + (to.y > b.y + b.h / 2 ? b.h : 0) };
  const [mx, my] = side ? [(to.x - from.x) / 2, 0] : [0, (to.y - from.y) / 2];
  return `M${from.x} ${from.y}C${from.x + mx} ${from.y + my} ${to.x - mx} ${to.y - my} ${to.x} ${to.y}`;
}

/** How far along a line the point nearest to this one is, from 0 to 1. */
export function nearest(d: string, { x, y }: { x: number; y: number }): number {
  const off = (t: number) => { const p = pointOn(d, t); return Math.hypot(p.x - x, p.y - y); };
  return Array.from({ length: 61 }, (_, i) => i / 60).reduce((best, t) => (off(t) < off(best) ? t : best), 0.5);
}
