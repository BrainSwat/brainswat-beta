import { describe, expect, it } from "vitest";
import { CANVAS, DELIVER, EMPTY, MEMORY, SKILLS, close, closeOthers, compare, fileTab, isTwo, join, move, open, pin, restore, reviewTab, show, split, tabsOf, type Layout } from "./tabs";

const at = (path: string) => ({ projectId: "p", path });
const file = (path: string) => fileTab(at(path));
const temp = (path: string) => fileTab(at(path), { temp: true });
const ids = (l: Layout) => l.groups.map((g) => g.map((t) => t.id.replace("file:integration:", "")).join(" "));
const put = (...tabs: Parameters<typeof open>[1][]) => tabs.reduce((l, t) => open(l, t), EMPTY);

describe("opening", () => {
  it("a file opened by one click gives way to the next, one that was kept does not", () => {
    expect(ids(put(temp("a"), temp("b")))).toEqual(["canvas b"]);
    expect(ids(open(pin(put(temp("a")), file("a").id), temp("b")))).toEqual(["canvas a b"]);
    expect(tabsOf(open(put(temp("a")), file("a"))).some((t) => t.temp)).toBe(false); // opened a second time, to keep
  });
  it("beside the one in front; what is open comes to the front where it is", () => {
    const l = put(file("a"), file("b"));
    expect(ids(open(show(l, "canvas"), file("c")))).toEqual(["canvas c a b"]);
    expect(open(show(l, "canvas"), file("a")).on).toEqual([file("a").id]);
  });
  it("one path in the newest code, in the main branch and in two attempts of a task are four files", () => {
    const all = [at("a"), { ...at("a"), ref: "main" as const }, { ...at("a"), taskId: "t", attemptNo: 1 }, { ...at("a"), taskId: "t", attemptNo: 2 }];
    expect(new Set(all.map((s) => fileTab(s).id)).size).toBe(4);
    expect(fileTab(at("a")).id).toBe(fileTab({ ...at("a"), ref: "integration" }).id);
  });
});

describe("closing", () => {
  it("brings the next one to the front, the last one's neighbour at the end, and never closes the canvas", () => {
    const l = put(file("a"), file("b"), file("c"));
    expect(close(show(l, file("b").id), file("b").id).on).toEqual([file("c").id]);
    expect(close(l, file("c").id).on).toEqual([file("b").id]);
    expect(close(l, "canvas")).toBe(l);
    expect(ids(closeOthers(l, file("b").id))).toEqual(["canvas b"]);
    expect(ids(closeOthers(put(file("a"), DELIVER, file("b")), file("b").id, (id) => id === DELIVER.id))).toEqual(["canvas deliver b"]);
  });
});

describe("two beside each other", () => {
  it("the one in front goes to the right, the last one while that is the canvas; again: one row", () => {
    const l = put(file("a"), file("b"));
    expect(ids(split(show(l, file("a").id)))).toEqual(["canvas b", "a"]);
    expect(ids(split(show(l, "canvas")))).toEqual(["canvas a", "b"]);
    expect(ids(split(split(l)))).toEqual(["canvas a b"]);
    expect(split(EMPTY)).toBe(EMPTY);
  });
  it("moving: to a place, over to the other side, and back out of a group that is then gone", () => {
    const l = put(file("a"), file("b"), file("c"));
    expect(ids(move(l, file("c").id, 0, 0))).toEqual(["canvas c a b"]); // never before the canvas
    expect(ids(move(l, file("a").id, 0, 3))).toEqual(["canvas b c a"]);
    const two = move(l, file("b").id, 1);
    expect(ids(move(two, file("a").id, 1, 0))).toEqual(["canvas c", "a b"]);
    expect(ids(move(two, file("b").id, 0, 1))).toEqual(["canvas b a c"]);
    expect(move(l, "canvas", 1)).toBe(l);
    expect(tabsOf(move(put(temp("a")), file("a").id, 1)).some((t) => t.temp)).toBe(false);
  });
  it("comparing puts the file before its change on the left", () => {
    const l = compare(put(file("a"), file("b")), at("a"));
    expect(ids(l)).toEqual(["canvas b a:was", "a"]);
    expect(l.on).toEqual([fileTab(at("a"), { was: true }).id, file("a").id]);
    expect(ids(compare(l, at("a")))).toEqual(["canvas b a:was", "a"]);
  });
});

describe("after a reload", () => {
  it("finds the same again, but no delivery", () => {
    const l = compare(put(MEMORY, SKILLS, reviewTab("t"), temp("b")), at("a"));
    expect(restore(JSON.stringify(l))).toEqual(l);
    expect(ids(restore(JSON.stringify(put(file("a"), DELIVER))))).toEqual(["canvas a"]);
  });
  it("takes nothing on trust", () => {
    for (const bad of [null, "", "{", "[]", "7", '{"groups":3}', '{"groups":[null,[{}]],"on":[4],"focus":9}']) expect(restore(bad)).toEqual(EMPTY);
    expect(ids(restore(JSON.stringify({ groups: [[file("a")], [file("a"), CANVAS]], on: ["nowhere"], focus: 1 })))).toEqual(["canvas a"]);
  });
});

it("whatever is done, the canvas stays first, there are at most two groups, and what is in front is there", () => {
  let seed = 7;
  const any = (n: number) => (seed = (seed * 48271) % 2147483647) % n;
  const names = ["a", "b", "c", "d"];
  let l = EMPTY;
  for (let i = 0; i < 4000; i += 1) {
    const name = names[any(4)]!, id = any(9) ? file(name).id : "canvas";
    const before = l;
    l = [() => open(l, temp(name)), () => open(l, file(name), any(2)), () => close(l, id), () => move(l, id, any(2), any(5)), () => split(l), () => pin(l, id), () => show(l, id), () => compare(l, at(name)), () => join(l), () => open(l, reviewTab(name))][any(10)]!();
    const all = tabsOf(l).map((t) => t.id);
    const fine = l.groups[0]![0]!.id === "canvas" && all.filter((x) => x === "canvas").length === 1 && new Set(all).size === all.length && l.groups.length <= 2 && l.on.length === l.groups.length
      && l.groups.every((g, n) => g.length > 0 && g.some((t) => t.id === l.on[n]) && g.filter((t) => t.temp).length <= 1) && l.focus < l.groups.length && isTwo(l) === (l.groups.length === 2);
    if (!fine) throw new Error(`${JSON.stringify(before)}\n→ ${JSON.stringify(l)}`);
    expect(restore(JSON.stringify(l))).toEqual(l);
  }
});
