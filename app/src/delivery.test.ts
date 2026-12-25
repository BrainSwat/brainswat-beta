import { expect, it, vi } from "vitest";

vi.stubGlobal("localStorage", { getItem: () => "en", setItem: () => undefined });
vi.stubGlobal("window", { addEventListener: () => undefined });
const { bareText } = await import("./Delivery");

it("what was never tested says so, and where it is written to", () => {
  const details = { path: "/home/me/notes", node_id: "laptop" } as Parameters<typeof bareText>[0]["details"];
  expect(bareText({ kind: "write_back", details })).toMatch(/no check command.*straight into your folder/);
  expect(bareText({ kind: "node_export", details })).toMatch(/straight into the folder on laptop/);
  expect(bareText({ kind: "write_back", details }, true)).toMatch(/from the next task on; nothing has tested.*straight into your folder/);
  expect(bareText({ kind: "pull_request", details })).not.toMatch(/folder/);
});
