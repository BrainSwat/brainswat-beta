import { expect, it, vi } from "vitest";
import type { Added } from "./attach";

vi.hoisted(() => Object.assign(globalThis, { localStorage: { getItem: () => "zh" } }));
const { LARGEST, allThere, at, dropped, filesNote, nameOf, pasted, tooLarge } = await import("./attach");

const one = (key: string, more: Partial<Added> = {}): Added => ({ key, place: "p/new", name: key, size: 1, ...more });
const there = (key: string, kind: "picture" | "file" = "picture") => one(key, { file: { file_id: `file-${key}`, name: key, kind, size: 1 } });
const file = (name: string) => new File(["x"], name);

it("a box has the files that were added in it, and sends only when all of them are there", () => {
  const all = [there("a"), one("b"), { ...there("c"), place: "p/talk/1" }];
  expect(at(all, "p/new").map((x) => x.key)).toEqual(["a", "b"]);
  expect([allThere([]), allThere([there("a")]), allThere([there("a"), one("b")]), allThere([one("a", { error: "no" })])]).toEqual([true, true, false, false]);
});
it("what the server would refuse is said before it is sent there", () => {
  expect(tooLarge(LARGEST)).toBe("");
  expect(tooLarge(LARGEST + 1)).toContain("20 MB");
  expect(tooLarge(0)).not.toBe("");
});
it("a screenshot gets a name that tells it from the next one, and no other file does", () => {
  expect(nameOf({ name: "image.png" }, new Date(2026, 11, 26, 9, 5, 7))).toBe("截图 09.05.07.png");
  expect(nameOf({ name: "错误.log" })).toBe("错误.log");
});
it("text that is pasted stays text, also when the clipboard holds a picture of it", () => {
  const shot = file("image.png");
  expect(pasted({ files: [shot], getData: () => "" })).toEqual([shot]);
  expect(pasted({ files: [shot], getData: (type) => (type === "text/plain" ? "a\tb" : "") })).toEqual([]);
});
it("a folder is told apart from the files dropped with it", () => {
  const item = (name: string, isDirectory: boolean) => ({ kind: "file", webkitGetAsEntry: () => ({ isDirectory }), getAsFile: () => file(name) });
  const got = dropped({ items: [item("src", true), item("a.png", false), { kind: "string" }] as never, files: [] as never });
  expect([got.folders, got.files.map((f) => f.name)]).toEqual([true, ["a.png"]]);
});
it("says before sending when files would not get there, and when a model may not see pictures", () => {
  const yes = { state: "yes", pictures: true } as const, maybe = { state: "yes", pictures: false } as const;
  expect(filesNote([], "Codex", "P", maybe)).toBeNull();
  expect(filesNote([there("a")], null, "P", yes)).toBeNull();
  expect(filesNote([there("a", "file")], null, "P", maybe)).toBeNull();
  expect(filesNote([there("a")], null, "Kimi", maybe)).toMatchObject({ stops: false, text: expect.stringContaining("Kimi") });
  expect(filesNote([there("a")], "Codex", "P", yes)).toMatchObject({ stops: true, text: expect.stringContaining("Codex") });
  for (const state of ["too_old", "own_session"] as const) expect(filesNote([there("a")], null, "P", { state, pictures: false })?.stops).toBe(true);
});
