import { expect, it } from "vitest";
import { LONGEST, MOST, arrived, draftAt, keyFor, move, pack, placeOf, sent, taskPlace, unpack, write, type Drafts } from "./drafts";

const shop = placeOf("shop", null), web = placeOf("web", null), talk = placeOf("shop", "c-1");
const typed = (...all: [string, string][]): Drafts => all.reduce<Drafts>((now, [place, text]) => write(now, place, text), []);

it("every box has a place of its own", () => {
  const places = [shop, web, talk, placeOf("shop", "c-2"), placeOf("web", "c-1"), taskPlace("shop", "c-1"), placeOf("shop", "new"), taskPlace("shop", "new")];
  expect(new Set(places).size).toBe(places.length);
});
it("a text is found where it was typed and nowhere else", () => {
  const all = typed([shop, "for shop"], [talk, "for the talk"]);
  expect([shop, web, talk, placeOf("shop", "c-2"), taskPlace("shop", "c-1")].map((p) => draftAt(all, p))).toEqual(["for shop", "", "for the talk", "", ""]);
  expect(draftAt(write(all, shop, "changed"), talk)).toBe("for the talk");
  expect(write(all, shop, "")).toEqual([[talk, "for the talk"]]);
  expect(write(all, shop, "for shop")).toBe(all); // nothing changed: nothing is drawn again
});
it("what arrived is gone, and only that", () => {
  const all = typed([shop, " go \n"], [web, "go"]);
  expect(sent(all, shop, "go")).toEqual([[web, "go"]]);
  expect(draftAt(sent(typed([shop, "go\nand then this"]), shop, "go"), shop)).toBe("and then this"); // typed on while it was sent
  expect(draftAt(sent(typed([shop, "going home"]), shop, "go"), shop)).toBe("going home"); // made into another text
  expect(draftAt(sent(typed([shop, "else"]), shop, "go"), shop)).toBe("else");
  expect(sent([], shop, "go")).toEqual([]);
});
it("the text of a new conversation goes along to its ID when it did not arrive, and does not stay in the empty one", () => {
  expect(move(typed([web, "x"], [shop, "first"]), shop, talk)).toEqual([[web, "x"], [talk, "first"]]);
  const all = typed([talk, "again"]);
  expect([move(all, talk, talk), move(all, shop, talk)]).toEqual([all, all]);
});
it("the oldest go when there are many, and one that is written in again is not old", () => {
  let all = typed([shop, "early"], [web, "stays"]);
  for (let n = 0; n < MOST - 2; n += 1) all = write(all, placeOf("p", String(n)), "x");
  all = write(write(all, web, "stays!"), talk, "one more");
  expect([all.length, draftAt(all, shop), draftAt(all, web), draftAt(all, talk)]).toEqual([MOST, "", "stays!", "one more"]);
});
it("a reload finds them; one that is too long is left out whole, and anything strange is ignored", () => {
  const all = typed([shop, "a“b”\n中"], [web, "x".repeat(LONGEST + 1)], [talk, "y".repeat(LONGEST)]);
  expect(unpack(pack(all)).map(([place]) => place)).toEqual([shop, talk]);
  expect(draftAt(unpack(pack(all)), shop)).toBe("a“b”\n中");
  expect([null, "", "{", "{}", "7", "[1,null,[\"a\"],[\"a\",3],[\"a\",\"\"]]"].map(unpack)).toEqual([[], [], [], [], [], []]);
});
it("the same words keep their key until they arrive", () => {
  const key = keyFor("a");
  expect([keyFor("a") === key, keyFor("b") === key]).toEqual([true, false]);
  arrived("a");
  expect(keyFor("a")).not.toBe(key);
});
