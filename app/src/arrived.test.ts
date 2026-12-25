import { beforeAll, expect, test, vi } from "vitest";

let folder: typeof import("./arrived");
beforeAll(async () => {
  Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
  vi.resetModules();
  folder = await import("./arrived");
});
const found = { branch: null, uncommitted: 0, repositories: [], error: null };
const said = (over: object, file: string | null = null) => folder.foundLines({ folders: ["/code/shop"], file, found: { ...found, ...over } }).map((line) => `${line.tone}: ${line.text}`);

test("what arrived is taken once, and the last one counts", () => {
  const page = { bswatArrived: [["/code/old"], ["/code/shop & co", "/code/商店"]] };
  expect(folder.takeArrived(page)).toEqual(["/code/shop & co", "/code/商店"]);
  expect(folder.takeArrived(page)).toBeNull();
  expect(folder.takeArrived({})).toBeNull();
  expect(folder.takeArrived({ bswatArrived: [[]] })).toBeNull();
});

test("a folder says what it is before it is opened", () => {
  expect(said({ branch: "main", uncommitted: 1 })).toEqual(["ok: shop: a Git repository, branch main", "wait: 1 uncommitted change will not come along"]);
  expect(said({})).toEqual(["ok: shop: a folder, not a Git repository"]);
  expect(said({}, "notes.txt")[0]).toMatch(/^wait: notes\.txt is a file/);
  expect(said({ error: "This is a home folder or a whole drive" })).toEqual(["bad: This is a home folder or a whole drive"]);
  expect(said({ repositories: ["api", "web"] })).toEqual([]); // the form asks which way to open them
});
