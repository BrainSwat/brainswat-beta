// What is open in the middle and where: one row of tabs, or two beside each other. No React.
import type { Source } from "./Files";

/** `temp`: opened by one click, the next file opened so takes its place. `was`: the file as it was before the change. */
export type Tab = { id: string; temp?: true } & ({ kind: "canvas" } | { kind: "deliver" } | { kind: "memory" } | { kind: "skills" } | { kind: "review"; task: string } | { kind: "file"; source: Source; was?: true });
/** `on`: the tab in front in each group; `focus`: the group used last. The canvas is always the first tab of the first group. */
export interface Layout { groups: Tab[][]; on: string[]; focus: number }

export const CANVAS: Tab = { id: "canvas", kind: "canvas" };
export const DELIVER: Tab = { id: "deliver", kind: "deliver" };
export const MEMORY: Tab = { id: "memory", kind: "memory" };
export const SKILLS: Tab = { id: "skills", kind: "skills" };
export const EMPTY: Layout = { groups: [[CANVAS]], on: ["canvas"], focus: 0 };
export const reviewTab = (task: string): Tab => ({ id: `review:${task}`, kind: "review", task });
/** The same path in the newest code, in the main branch and in one attempt of a task are different files. */
export function fileTab(source: Source, more: { temp?: true; was?: true } = {}): Tab {
  const of = source.taskId ? `${source.taskId}#${source.attemptNo ?? ""}` : source.ref ?? "integration";
  return { id: `file:${of}:${source.path}${more.was ? ":was" : ""}`, kind: "file", source, ...more };
}

const holds = (l: Layout, id: string) => l.groups.findIndex((g) => g.some((t) => t.id === id));
const swap = <V,>(list: V[], at: number, by: V): V[] => list.map((x, i) => (i === at ? by : x));
const kept = ({ temp, ...tab }: Tab): Tab => tab as Tab;
export const tabsOf = (l: Layout): Tab[] => l.groups.flat();
export const isOpen = (l: Layout, id: string): boolean => holds(l, id) >= 0;
export const isTwo = (l: Layout): boolean => l.groups.length > 1;

/** Brings a tab to the front. */
export function show(l: Layout, id: string): Layout {
  const g = holds(l, id);
  return g < 0 || (l.on[g] === id && l.focus === g) ? l : { ...l, on: swap(l.on, g, id), focus: g };
}
export const pin = (l: Layout, id: string): Layout => (tabsOf(l).some((t) => t.id === id && t.temp) ? { ...l, groups: l.groups.map((g) => g.map((t) => (t.id === id ? kept(t) : t))) } : l);

/** What stood beside it comes to the front; a group without tabs goes. */
export function close(l: Layout, id: string): Layout {
  const g = holds(l, id);
  if (g < 0 || id === CANVAS.id) return l;
  const group = l.groups[g]!, at = group.findIndex((t) => t.id === id), left = group.filter((t) => t.id !== id);
  if (!left.length) return { groups: l.groups.filter((_, i) => i !== g), on: l.on.filter((_, i) => i !== g), focus: 0 };
  return { ...l, groups: swap(l.groups, g, left), on: l.on[g] === id ? swap(l.on, g, (left[at] ?? left[at - 1])!.id) : l.on };
}
/** All but this one, the canvas and what may not be closed now. */
export const closeOthers = (l: Layout, id: string, stays: (id: string) => boolean = () => false): Layout => tabsOf(l).reduce((now, t) => (t.id === id || stays(t.id) ? now : close(now, t.id)), l);

/** Opens a tab in group `to`, beside the one in front; one that is open already comes to the front where it is. */
export function open(l: Layout, tab: Tab, to = l.focus): Layout {
  if (isOpen(l, tab.id)) return show(tab.temp ? l : pin(l, tab.id), tab.id);
  if (to >= l.groups.length) return { groups: [...l.groups, [tab]], on: [...l.on, tab.id], focus: l.groups.length };
  const group = [...l.groups[to]!], old = tab.temp ? group.findIndex((t) => t.temp) : -1;
  if (old >= 0) group[old] = tab; else group.splice(group.findIndex((t) => t.id === l.on[to]) + 1, 0, tab);
  return { groups: swap(l.groups, to, group), on: swap(l.on, to, tab.id), focus: to };
}

/** Puts a tab at place `at` of group `to`; a second group is made when there is none. What was moved by hand stays open. */
export function move(l: Layout, id: string, to: number, at = Infinity): Layout {
  const from = holds(l, id), tab = l.groups[from]?.find((t) => t.id === id);
  if (!tab || id === CANVAS.id) return l;
  const rest = close(l, id); // a second group that held only this one is gone now
  const goal = Math.min(to, rest.groups.length, 1);
  if (goal === rest.groups.length) return { groups: [...rest.groups, [kept(tab)]], on: [...rest.on, id], focus: goal };
  const group = [...rest.groups[goal]!];
  group.splice(Math.max(goal ? 0 : 1, at), 0, kept(tab));
  return { groups: swap(rest.groups, goal, group), on: swap(rest.on, goal, id), focus: goal };
}

/** Both groups in one row: by choice, or while there is no room for two. */
export const join = (l: Layout): Layout => (isTwo(l) ? { groups: [onlyOneTemp(l.groups.flat(), l.on[l.focus]!)], on: [l.on[l.focus]!], focus: 0 } : l);
const onlyOneTemp = (group: Tab[], front: string): Tab[] => {
  const stays = group.find((t) => t.temp && t.id === front) ?? group.find((t) => t.temp);
  return group.map((t) => (t.temp && t !== stays ? kept(t) : t));
};
/** Two beside each other: what is looked at goes to the right, or the last tab while that is the canvas. A second time: one row again. */
export function split(l: Layout): Layout {
  if (isTwo(l)) return join(l);
  return move(l, l.on[0] === CANVAS.id ? l.groups[0]!.at(-1)!.id : l.on[0]!, 1);
}
/** The file before its change on the left, after it on the right. */
export function compare(l: Layout, source: Source): Layout {
  const [before, after] = [fileTab(source, { was: true }), fileTab(source)];
  return open(open(close(close(l, after.id), before.id), before, 0), after, 1);
}

/** What a reload of the window finds again. Nothing in it is taken on trust; a delivery is begun anew. */
export function restore(text: string | null): Layout {
  let read: { groups?: unknown; on?: unknown; focus?: unknown } | null = null;
  try { read = JSON.parse(text ?? "null"); } catch { /* as if nothing was kept */ }
  const seen = new Set<string>();
  const groups = (Array.isArray(read?.groups) ? read.groups : []).slice(0, 2).map((g) => onlyOneTemp((Array.isArray(g) ? g : []).flatMap((t: any): Tab[] => {
    const tab = t?.kind === "review" && typeof t.task === "string" ? reviewTab(t.task) : t?.kind === "memory" ? MEMORY : t?.kind === "skills" ? SKILLS
      : t?.kind === "file" && typeof t.source?.path === "string" && typeof t.source.projectId === "string" ? fileTab(t.source as Source, { ...(t.temp ? { temp: true } : {}), ...(t.was ? { was: true } : {}) }) : null;
    if (!tab || seen.has(tab.id)) return [];
    seen.add(tab.id);
    return [tab];
  }), ""));
  const all = [[CANVAS, ...(groups[0] ?? [])], ...(groups[1]?.length ? [groups[1]] : [])];
  const on = Array.isArray(read?.on) ? read.on : [];
  return { groups: all, on: all.map((g, i) => (g.some((t) => t.id === on[i]) ? on[i] as string : g[0]!.id)), focus: read?.focus === 1 && all.length > 1 ? 1 : 0 };
}
