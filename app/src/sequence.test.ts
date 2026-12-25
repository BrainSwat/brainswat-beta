import { beforeAll, describe, expect, it, vi } from "vitest";
import type { InboxItem, Run, Task } from "./types";

vi.hoisted(() => {
  Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
});
let seq: typeof import("./sequence");
let view: typeof import("./Order");
beforeAll(async () => { seq = await import("./sequence"); view = await import("./Order"); });

const task = (id: string, depends_on: string[] = [], status = "BLOCKED_DEPS"): Task => ({
  task_id: id, run_id: "r", title: id, status, target_agent: "x", attempt_no: 1, updated_at: "", depends_on,
});
const run = (tasks: Task[], status = "ACTIVE"): Run => ({ run_id: "r", title: "r", status, started_at: "", tasks });
const diamond = [task("a"), task("b", ["a"]), task("c", ["a"]), task("d", ["a", "b", "c"])];
const big = Array.from({ length: 15 }, (_, i) => task(`t${i}`, i < 3 ? [] : [`t${i % 3}`, `t${i - 2}`, `t${Math.floor(i / 2)}`]));

const chain = Array.from({ length: 15 }, (_, i) => task(`c${i}`, i ? [`c${i - 1}`, ...(i > 6 ? ["c2"] : [])] : []));

describe("the order of tasks", () => {
  it("does not repeat a wait that follows from the others", () => {
    expect(seq.waitsFor(diamond).get("d")).toEqual(["b", "c"]);
  });
  it("ends on a circle, a task that waits for itself, and one that is not there", () => {
    const waits = seq.waitsFor([task("a", ["b"]), task("b", ["a", "b", "gone"]), task("c", ["b"])]);
    expect([...waits]).toEqual([["a", []], ["b", ["a"]], ["c", ["b"]]]);
  });
  it("puts every task below what it waits for, over no other task, and no line behind one", () => {
    const crowd = [task("a"), ...Array.from({ length: 13 }, (_, i) => task(`m${i}`, ["a"])), task("z", Array.from({ length: 13 }, (_, i) => `m${i}`))];
    for (const [tasks, cap, width] of [[diamond, 4], [big, 4], [crowd, 4], [chain, 4], [big, 2, 522], [crowd, 2, 522]] as const) {
      const { nodes, pieces, nodeW, w, h } = seq.draw([...tasks], cap, width);
      const at = new Map(nodes.map((n) => [n.id, n]));
      for (const [id, deps] of seq.waitsFor([...tasks])) for (const dep of deps) { // below it, or in a column further right
        expect(at.get(id)!.y > at.get(dep)!.y || at.get(id)!.x >= at.get(dep)!.x + nodeW).toBe(true);
      }
      for (const [, x, y] of pieces.flatMap((p) => [...p.d.matchAll(/([-\d.]+) ([-\d.]+)/g)])) {
        expect(Number(x) >= 0 && Number(x) <= w && Number(y) >= 0 && Number(y) <= h).toBe(true);
      }
      for (const [i, n] of nodes.entries()) {
        for (const o of nodes.slice(i + 1)) expect(n.y !== o.y || Math.abs(n.x - o.x) >= nodeW).toBe(true);
        const inside = (x: number, y: number) => x > n.x && x < n.x + nodeW && y > n.y && y < n.y + seq.NODE_H;
        for (const p of pieces) { // every straight part and every bend, a point every few pixels
          const points = [...p.d.matchAll(/([-\d.]+) ([-\d.]+)/g)].map((m) => [Number(m[1]), Number(m[2])] as const);
          for (const [j, [x, y]] of points.entries()) {
            const [u, v] = points[j + 1] ?? [x, y];
            expect(Array.from({ length: 41 }, (_, k) => inside(x + (u - x) * k / 40, y + (v - y) * k / 40)).some(Boolean)).toBe(false);
          }
        }
      }
      expect(nodeW).toBeGreaterThan(180);
      if (width) expect(w).toBeLessThanOrEqual(width);
    }
  });
  it("shows nothing when nothing waits, when the batch is over, or for tasks given up", () => {
    expect(seq.orderOf([run([task("a"), task("b")])], 4)).toBeNull();
    expect(seq.orderOf([run(diamond, "COMPLETED")], 4)).toBeNull();
    const order = seq.orderOf([run([...diamond, task("e", ["a"], "DROPPED")])], 4)!;
    expect(order.parts[0]!.drawing.nodes.map((n) => n.id)).not.toContain("e");
  });
  it("moves cards apart that would lie over each other, and no others", () => {
    const card = (id: string, x: number, y: number) => ({ id, x, y, w: 264, h: 180 });
    const tops = seq.spread([card("c", 0, 230), card("a", 0, 0), card("b", 0, 110), card("beside", 400, 50), card("below", 0, 700)]);
    expect(Object.fromEntries(tops)).toEqual({ a: 0, b: 200, c: 400, beside: 50, below: 700 });
  });
  it("finds a free place, and stays there while it is free", () => {
    const cards = [{ x: 0, y: 0, w: 264, h: 120 }, { x: 400, y: 0, w: 264, h: 120 }];
    const size = { w: 500, h: 300 };
    const at = seq.freeSpot(size, cards, cards[1]!, [], null);
    expect(cards.every((c) => at.x >= c.x + c.w || at.x + size.w <= c.x || at.y >= c.y + c.h || at.y + size.h <= c.y)).toBe(true);
    expect(seq.freeSpot(size, cards, cards[0]!, [], at)).toBe(at);
    const wire = `M${at.x + 100} ${at.y - 200}C${at.x + 100} ${at.y} ${at.x + 100} ${at.y + 100} ${at.x + 100} ${at.y + 200}`;
    expect(seq.freeSpot(size, cards, cards[1]!, [wire, wire], null)).not.toEqual(at); // off a line between cards
    const onTop = { ...cards[0]!, x: at.x + 20, y: at.y + 20 };
    expect(seq.freeSpot(size, [cards[1]!, onTop], cards[1]!, [], at)).not.toEqual(at);
  });
});

describe("where a task stands", () => {
  const say = (t: Task, all: Task[] = [t], inbox: InboxItem[] = []) => view.standing(t, all, inbox);
  it("names what it still waits for, and says when that was dropped", () => {
    const d = task("d", ["a", "b"]);
    expect(say(d, [task("a", [], "ACCEPTED"), task("b", [], "RUNNING"), d]).text).toBe("Waits for “b”");
    expect(say(d, [task("a", [], "DROPPED"), task("b"), d])).toEqual({ tone: "wait", text: "“a” before it was dropped" });
    expect(say(task("q", ["gone"], "QUEUED")).text).toBe("Queued");
  });
  it("tells the orchestrator's review from the operator's", () => {
    const t = task("a", [], "IN_REVIEW");
    expect(say(t).text).toBe("Waits for the orchestrator's review");
    expect(view.standing(t, [t], [], true)).toEqual({ tone: "run", text: "The orchestrator reviews it" });
    expect(say(t, [t], [{ kind: "review", run_id: "r", task_id: "a", actions: [] }]).tone).toBe("wait");
  });
});
