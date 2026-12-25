// Which task waits for which: the picture of it, and a free place for it on the canvas. No React and no requests here.
import { openRuns } from "./flow";
import type { Run, Task } from "./types";

export interface Box { x: number; y: number; w: number; h: number }
/** One piece of an arrow; pieces with a common end are drawn once, so it lists every pair it belongs to. */
export interface Piece { d: string; tip: { x: number; y: number } | null; links: [from: string, to: string][] }
export interface Drawing { w: number; h: number; nodeW: number; nodes: { id: string; x: number; y: number }[]; pieces: Piece[] }
export interface Order { w: number; h: number; parts: { run: Run; tasks: Task[]; top: number; drawing: Drawing }[] }

export const NODE_H = 72;
const NODE_W = 212;
const ROW_GAP = 42;
const COL_GAP = 14;
const SHAPE = 1.25; // the canvas is about this much wider than high
export const PAD = 16;
export const HEAD = 44;
export const TITLE = 28;

export const kept = (task: Task): boolean => !["CANCELLED", "DROPPED"].includes(task.status) && !task.archived_at;

/** The tasks each one waits for, in an order that can be drawn: unknown ones are left out, a circle is cut open, and a
 *  wait that follows from another (A before B before C, so A before C) is not repeated. */
export function waitsFor(tasks: Task[]): Map<string, string[]> {
  const left = new Map(tasks.map((t) => [t.task_id, new Set(t.depends_on ?? [])]));
  for (const [id, deps] of left) for (const dep of deps) if (dep === id || !left.has(dep)) deps.delete(dep);
  const done = new Map<string, string[]>();
  const before = new Map<string, Set<string>>();
  while (left.size) {
    const ready = [...left].filter(([, deps]) => [...deps].every((dep) => done.has(dep)));
    for (const [id, deps] of ready.length ? ready : [...left].slice(0, 1)) {
      const known = [...deps].filter((dep) => done.has(dep));
      const direct = known.filter((dep) => !known.some((other) => before.get(other)!.has(dep)));
      before.set(id, new Set(known.flatMap((dep) => [dep, ...before.get(dep)!])));
      done.set(id, direct);
      left.delete(id);
    }
  }
  return done;
}

/** A line through these corners, each a little rounded. */
function bend(points: [number, number][]): string {
  return points.map(([x, y], i) => {
    const [before, after] = [points[i - 1], points[i + 1]];
    if (!before) return `M${x} ${y}`;
    if (!after) return `L${x} ${y}`;
    const near = ([a, b]: [number, number]) => {
      const cut = Math.min(8, Math.hypot(a - x, b - y) / 2);
      return `${x + Math.sign(a - x) * cut} ${y + Math.sign(b - y) * cut}`;
    };
    return `L${near(before)}Q${x} ${y} ${near(after)}`;
  }).join("");
}

/** Tasks in rows, each below everything it waits for, at most `cap` in a row. A wait that skips rows runs through a
 *  narrow lane of its own in them, so no line passes behind a task. A long chain goes on in a column beside the first.
 *  `width` squeezes the tasks into that much room, in one column. */
export function draw(tasks: Task[], cap: number, width?: number): Drawing {
  const waits = waitsFor(tasks);
  const ids = [...waits.keys()];
  const next = new Map(ids.map((id) => [id, ids.filter((other) => waits.get(other)!.includes(id))]));
  const tail = new Map<string, number>(); // how much still hangs on it: the longest chain gets the upper row
  for (const id of [...ids].reverse()) tail.set(id, Math.max(0, ...next.get(id)!.map((n) => tail.get(n)! + 1)));
  const depth = new Map<string, number>();
  for (const id of ids) depth.set(id, Math.max(0, ...waits.get(id)!.map((dep) => depth.get(dep)! + 1)));

  const rows: string[][] = [];
  const rowOf = new Map<string, number>();
  const put = (id: string, from: number) => {
    let row = from;
    while ((rows[row] ??= []).length >= cap) row += 1;
    rows[row]!.push(id);
    rowOf.set(id, row);
  };
  const alone = (id: string) => !waits.get(id)!.length && !next.get(id)!.length;
  for (const id of ids.filter((x) => !alone(x)).sort((a, b) => depth.get(a)! - depth.get(b)! || tail.get(b)! - tail.get(a)!)) {
    put(id, Math.max(0, ...waits.get(id)!.map((dep) => rowOf.get(dep)! + 1)));
  }
  const tied = rows.length;
  for (const id of ids.filter(alone)) put(id, tied);

  // Lines from one task, or to one task, share a lane; lines with nothing in common never do.
  const steps = new Map<string, { row: number; a: string; b: string; links: [string, string][] }>();
  const isLane = (key: string) => key.startsWith("|");
  for (const to of ids) for (const from of waits.get(to)!) {
    const lane = next.get(from)!.length >= waits.get(to)!.length ? `|from ${from}` : `|to ${to}`;
    let at = from;
    for (let row = rowOf.get(from)!; row < rowOf.get(to)!; row += 1) {
      const b = row + 1 === rowOf.get(to) ? to : lane;
      if (b === lane && !rows[row + 1]!.includes(lane)) rows[row + 1]!.push(lane);
      const key = `${row} ${at} ${b}`;
      if (!steps.has(key)) steps.set(key, { row, a: at, b, links: [] });
      steps.get(key)!.links.push([from, to]);
      at = b;
    }
  }

  const lanes = Math.max(0, ...rows.map((row) => row.filter(isLane).length));
  const nodeW = width === undefined ? NODE_W : Math.min(NODE_W + 40, Math.floor((width - lanes * (COL_GAP + 2) - (cap - 1) * COL_GAP) / cap));
  const place = (order: string[][]) => order.map((row) => {
    const size = (key: string) => (isLane(key) ? 2 : nodeW);
    let x = -(row.reduce((sum, key) => sum + size(key), 0) + COL_GAP * (row.length - 1)) / 2;
    return new Map(row.map((key) => { const mid = x + size(key) / 2; x += size(key) + COL_GAP; return [key, mid]; }));
  });
  const all = [...steps.values()];
  const crossings = (at: Map<string, number>[]) => all.reduce((sum, s, i) => sum + all.slice(i + 1).filter((o) => o.row === s.row
    && (at[s.row]!.get(s.a)! - at[s.row]!.get(o.a)!) * (at[s.row + 1]!.get(s.b)! - at[s.row + 1]!.get(o.b)!) < 0).length, 0);
  // Every row in the order of what it is tied to above, then below, and again: the arrangement with the fewest crossings stays.
  let mids = place(rows);
  let best = { mids, crossings: crossings(mids) };
  for (let round = 0; round < 8 && best.crossings > 0 || round < 2; round += 1) {
    const down = round % 2 === 0;
    for (let i = 0; i < rows.length; i += 1) {
      const row = down ? i : rows.length - 1 - i;
      const pull = (key: string) => {
        const ties = down ? all.filter((s) => s.row === row - 1 && s.b === key).map((s) => mids[row - 1]!.get(s.a)!)
          : all.filter((s) => s.row === row && s.a === key).map((s) => mids[row + 1]!.get(s.b)!);
        return ties.length ? ties.reduce((a, b) => a + b, 0) / ties.length : mids[row]!.get(key)!;
      };
      const by = new Map(rows[row]!.map((key) => [key, pull(key)]));
      rows[row]!.sort((a, b) => by.get(a)! - by.get(b)!);
      mids = place(rows);
    }
    const now = crossings(mids);
    if (now < best.crossings) best = { mids, crossings: now };
  }

  // Columns: the rows cut into equal parts beside each other, when that makes the whole much less tall.
  const half = best.mids.map((row) => Math.max(...[...row].map(([key, mid]) => mid + (isLane(key) ? 1 : nodeW / 2))));
  const ROW = NODE_H + ROW_GAP;
  const cut = (count: number) => {
    const per = Math.ceil(rows.length / count);
    const turns = all.filter((s) => (s.row + 1) % per === 0);
    const side = 24 + 7 * Math.max(0, ...[...Array(count).keys()].map((c) => turns.filter((s) => Math.floor(s.row / per) === c).length)); // room for the lines that go on in the next one
    const wide = [...Array(count).keys()].map((c) => 2 * Math.max(...half.slice(c * per, (c + 1) * per), 0));
    const edge = count > 1 ? side : 0;
    return { per, side, wide, edge, w: wide.reduce((x, y) => x + y, 0) + side * 1.5 * (count - 1), h: per * ROW - ROW_GAP + 2 * edge };
  };
  const tall = (c: { w: number; h: number }) => Math.max(c.w / SHAPE, c.h);
  let form = cut(1);
  if (width === undefined) for (const count of [2, 3, 4]) {
    const other = cut(count);
    if (rows.length >= count * 3 && tall(other) < tall(form) * 0.8) form = other;
  }
  const { per, side, wide, edge, w, h } = form;
  const column = (row: number) => Math.floor(row / per);
  const x = (row: number, key: string) => best.mids[row]!.get(key)! + wide.slice(0, column(row)).reduce((sum, c) => sum + c + side * 1.5, 0) + wide[column(row)]! / 2;
  const top = (row: number) => edge + (row % per) * ROW;
  const turned = new Map<number, number>();
  const pieces = all.map(({ row, a, b, links }): Piece => {
    const [x1, x2] = [x(row, a), x(row + 1, b)];
    const [y0, y1, y2] = [top(row), top(row) + NODE_H, top(row + 1)];
    const end = isLane(b) ? y2 : y2 - 6;
    const tip = isLane(b) ? null : { x: x2, y: y2 - 1 };
    if (column(row) !== column(row + 1)) {
      const nth = turned.get(row) ?? 0;
      turned.set(row, nth + 1);
      const between = wide.slice(0, column(row) + 1).reduce((sum, c) => sum + c, 0) + side * 1.5 * column(row) + side * 0.75 + nth * 7 - (side - 24) / 2;
      return { d: bend([[x1, isLane(a) ? y0 : y1], [x1, h - edge + 12 + nth * 7], [between, h - edge + 12 + nth * 7], [between, edge - 16 - nth * 7], [x2, edge - 16 - nth * 7], [x2, end]]), tip, links };
    }
    return { d: `M${x1} ${isLane(a) ? y0 : y1}L${x1} ${y1}C${x1} ${y1 + ROW_GAP * 0.65} ${x2} ${y2 - ROW_GAP * 0.75} ${x2} ${end}`, tip, links };
  });
  const nodes = ids.map((id) => ({ id, x: x(rowOf.get(id)!, id) - nodeW / 2, y: top(rowOf.get(id)!) }));
  return { w, h, nodeW, nodes, pieces };
}

/** The open batches in which some task waits for another; null when there is no order to show. */
export function orderOf(runs: Run[], cap: number, width?: number): Order | null {
  const found = openRuns(runs).map((run) => ({ run, tasks: run.tasks.filter(kept) }))
    .filter(({ run, tasks }) => tasks.some((t) => t.depends_on?.some((dep) => dep !== t.task_id && run.tasks.some((o) => o.task_id === dep && !o.archived_at))));
  if (!found.length) return null;
  let y = HEAD;
  const parts = found.map(({ run, tasks }) => {
    const top = y + (found.length > 1 ? TITLE : 0);
    const drawing = draw(tasks, cap, width === undefined ? undefined : width - 2 * PAD);
    y = top + drawing.h + PAD;
    return { run, tasks, top, drawing };
  });
  return { w: width ?? Math.max(...parts.map((p) => p.drawing.w)) + 2 * PAD, h: y, parts };
}

const apart = (a: Box, b: Box, gap: number) => a.x >= b.x + b.w + gap || b.x >= a.x + a.w + gap || a.y >= b.y + b.h + gap || b.y >= a.y + a.h + gap;

/** Cards that would lie over each other, moved down until they do not: one that is dropped on another, or boards laid out when
 *  cards were lower. Upper cards keep their place. */
export function spread(cards: (Box & { id: string })[], gap = 20): Map<string, number> {
  const placed: Box[] = [];
  const tops = new Map<string, number>();
  for (const { id, ...card } of [...cards].sort((a, b) => a.y - b.y)) {
    let y = card.y;
    for (let hit: Box | undefined; (hit = placed.find((p) => !apart({ ...card, y }, p, 0)));) y = hit.y + hit.h + gap;
    placed.push({ ...card, y });
    tops.set(id, y);
  }
  return tops;
}

/** A place where a box of this size covers no card: near the project, off the lines between cards, rather after the cards than before
 *  them, and without making the whole much larger. Where it stood stays as long as it is free, so it does not jump about. */
export function freeSpot(size: { w: number; h: number }, cards: Box[], near: Box, lines: string[], last: { x: number; y: number } | null): { x: number; y: number } {
  if (last && cards.every((c) => apart({ ...last, ...size }, c, 12))) return last;
  const GAP = 44;
  const mid = (b: Box) => ({ x: b.x + b.w / 2, y: b.y + b.h / 2 });
  const [left, top] = [Math.min(...cards.map((c) => c.x)), Math.min(...cards.map((c) => c.y))];
  const [right, bottom] = [Math.max(...cards.map((c) => c.x + c.w)), Math.max(...cards.map((c) => c.y + c.h))];
  const curves = lines.map((d) => Array.from({ length: 21 }, (_, i): [number, number] => { const p = pointOn(d, i / 20); return [p.x, p.y]; }));
  const cost = (b: Box) => {
    const far = Math.max(0, near.x - b.x - b.w, b.x - near.x - near.w) + Math.max(0, near.y - b.y - b.h, b.y - near.y - near.h);
    const whole = Math.max((Math.max(right, b.x + b.w) - Math.min(left, b.x)) / SHAPE, Math.max(bottom, b.y + b.h) - Math.min(top, b.y));
    const crossed = curves.filter((points) => points.some(([x, y]) => !apart(b, { x, y, w: 0, h: 0 }, 0))).length;
    return far + 2 * whole + crossed * 300 + (b.x < left ? 250 : 0) + (b.y < top ? 250 : 0) + Math.abs(mid(b).x - mid(near).x) / 10;
  };
  const xs = cards.flatMap((c) => [c.x, c.x + c.w - size.w, mid(c).x - size.w / 2, c.x + c.w + GAP, c.x - GAP - size.w]);
  const ys = cards.flatMap((c) => [c.y, c.y + c.h - size.h, c.y + c.h + GAP, c.y - GAP - size.h]);
  let best = { x: left, y: bottom + GAP };
  let least = cost({ ...best, ...size });
  for (const x of new Set(xs)) for (const y of new Set(ys)) {
    const box = { x, y, ...size };
    if (!cards.every((c) => apart(box, c, GAP - 1))) continue;
    const now = cost(box);
    if (now < least) { least = now; best = { x, y }; }
  }
  return best;
}

/** The line between two cards: from side to side, or from edge to edge when one stands above the other. */
export function edgePath(p: Box, q: Box): string {
  const dx = q.x + q.w / 2 - p.x - p.w / 2;
  const dy = q.y + q.h / 2 - p.y - p.h / 2;
  if (Math.abs(dx) > 200) {
    const right = dx > 0;
    const [x1, x2] = [p.x + (right ? p.w : 0), q.x + (right ? 0 : q.w)];
    const [y1, y2, m] = [p.y + p.h / 2, q.y + q.h / 2, (x2 - x1) / 2];
    return `M${x1} ${y1}C${x1 + m} ${y1} ${x2 - m} ${y2} ${x2} ${y2}`;
  }
  const down = dy > 0;
  const [y1, y2] = [p.y + (down ? p.h : 0), q.y + (down ? 0 : q.h)];
  const [x1, x2, m] = [p.x + p.w / 2, q.x + q.w / 2, (y2 - y1) / 2];
  return `M${x1} ${y1}C${x1} ${y1 + m} ${x2} ${y2 - m} ${x2} ${y2}`;
}

/** A point of an "M p C p p p" curve, `t` of the way along it, and where the curve is heading there in degrees. */
export function pointOn(d: string, t: number): { x: number; y: number; turn: number } {
  const n = d.match(/-?[\d.]+(?:e-?\d+)?/g)!.map(Number);
  const u = 1 - t;
  const at = (i: number) => u ** 3 * n[i]! + 3 * u ** 2 * t * n[i + 2]! + 3 * u * t ** 2 * n[i + 4]! + t ** 3 * n[i + 6]!;
  const slope = (i: number) => u ** 2 * (n[i + 2]! - n[i]!) + 2 * u * t * (n[i + 4]! - n[i + 2]!) + t ** 2 * (n[i + 6]! - n[i + 4]!);
  return { x: at(0), y: at(1), turn: (Math.atan2(slope(1), slope(0)) * 180) / Math.PI };
}

/** Where a mark of this size can stand on a line without a card or another mark over it: as near to the middle as there is room. */
export function markSpot(d: string, size: { w: number; h: number }, taken: Box[]): { x: number; y: number } | null {
  for (const t of [0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74, 0.18, 0.82]) {
    const { x, y } = pointOn(d, t);
    const box = { x: x - size.w / 2, y: y - size.h / 2, ...size };
    if (taken.every((other) => apart(box, other, 3))) return { x, y };
  }
  return null;
}
