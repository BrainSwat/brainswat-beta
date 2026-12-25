import { afterEach, expect, test, vi } from "vitest";
import { address, firstProject, openProjects } from "./windows";

afterEach(() => vi.unstubAllGlobals());
const all = ["shop", "docs", "api"];

test("a window shows the project it was opened for, also when another window has it: that is told then", () => {
  expect(firstProject(all, "docs", new Set(["docs"]), "shop")).toBe("docs");
});
test("a window opened for none takes the last one used, unless another window has it", () => {
  expect(firstProject(all, null, new Set(), "docs")).toBe("docs");
  expect(firstProject(all, null, new Set(["docs"]), "docs")).toBe("shop");
  expect(firstProject(all, "gone", new Set(["shop"]), null)).toBe("docs");
});
test("with every project open it still shows one, and none without projects", () => {
  expect(firstProject(all, null, new Set(all), "api")).toBe("api");
  expect(firstProject([], null, new Set(), null)).toBeUndefined();
});
test("what is open is read from the locks; other locks and a browser without them are no project", async () => {
  vi.stubGlobal("navigator", { locks: { query: async () => ({ held: [{ name: "bswat-project:shop" }, { name: "else" }, {}] }) } });
  expect([...(await openProjects())]).toEqual(["shop"]);
  vi.stubGlobal("navigator", {});
  expect((await openProjects()).size).toBe(0);
});
test("any name can stand in an address", () => {
  expect(new URL(address("a&b 項/目"), "http://x").searchParams.get("project")).toBe("a&b 項/目");
});
