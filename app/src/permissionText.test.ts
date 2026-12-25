import { Fragment, createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";
import source from "./permissionText.ts?raw";
import type { AgentPermission, InboxItem, Level, TaskDetail, TaskPermission } from "./types";

const lang = vi.hoisted(() => {
  const kept = { now: "zh" };
  Object.assign(globalThis, { localStorage: { getItem: () => kept.now, setItem: () => undefined }, navigator: { language: "zh", userAgent: "", platform: "" } });
  return kept;
});
let zh: typeof import("./permissionText");
let en: typeof import("./permissionText");
let parts: typeof import("./Permission");
beforeAll(async () => {
  zh = await import("./permissionText");
  lang.now = "en";
  vi.resetModules();
  en = await import("./permissionText");
  parts = await import("./Permission");
});

const none = { read: [], edit: [], edit_net: [], full: [] };
const agent = (more: Partial<AgentPermission> = {}): AgentPermission => ({ ceiling: "edit_net", gaps: none, accepted: {}, worker_outdated: false, ...more });
const open = agent({ gaps: { ...none, edit: ["network"] } });
const old = agent({ gaps: { read: [], edit: ["unknown"], edit_net: ["unknown"] }, worker_outdated: true });
const waits = (reason: string, level: Level, ceiling: Level, gaps: string[] = []): TaskPermission => ({ level, waiting: { reason, level, ceiling, gaps }, needs: null, ran: null });

describe("handing a task to an agent", () => {
  it("says nothing and sends nothing when the usual level holds", () => {
    expect(en.sending(agent(), "Codex", null, "edit")).toEqual({ note: "", blocked: false, agrees: false, body: {} });
    expect(en.sending(agent(), "Codex", "edit_net", "edit")).toEqual({ note: "", blocked: false, agrees: false, body: { permission_level: "edit_net" } });
  });
  it("names a limit that does not hold, and only then counts sending as agreement", () => {
    const first = en.sending(open, "DSH", null, "edit");
    expect(first.note).toMatch(/still reach the network.*DSH in every project.*take it back in its settings/);
    expect(first).toMatchObject({ agrees: true, body: { accept_gaps: true } });
    expect(en.sending({ ...open, accepted: { edit: ["network"] } }, "DSH", null, "edit")).toEqual({ note: "", blocked: false, agrees: false, body: {} });
    expect(en.sending({ ...open, gaps: { ...none, edit: ["write", "network"] }, accepted: { edit: ["network"] } }, "DSH", null, "edit")).toMatchObject({ body: { accept_gaps: true }, note: expect.stringContaining("outside the project") });
    expect(en.sending(null, "DSH", null, "edit").body).toEqual({}); // its answer is not here: nothing was said, so nothing is accepted
  });
  it("allows a level above the ceiling for this task only when it was chosen; the usual one stays below without a word", () => {
    expect(en.sending(agent({ ceiling: "edit" }), "Codex", "full", "edit")).toMatchObject({ body: { permission_level: "full" }, note: expect.stringMatching(/this task only.*any file on its computer/) });
    const low = agent({ ceiling: "edit" });
    expect([en.within(low, "edit_net"), en.within(low, "read"), en.within(agent(), "edit_net"), en.within(null, "edit_net")]).toEqual(["edit", "read", "edit_net", "edit_net"]);
    expect(en.sending(low, "Codex", null, en.within(low, "edit_net"))).toEqual({ note: "", blocked: false, agrees: false, body: {} });
    // It cannot change a file at its ceiling, so handing it code allows the smallest level that can, and says so.
    const looks = agent({ ceiling: "read" });
    expect([en.within(looks, "edit_net"), en.within(looks, "read")]).toEqual(["edit", "read"]);
    expect(en.sending(looks, "Codex", null, "edit")).toMatchObject({ blocked: false, body: { permission_level: "edit" }, note: expect.stringContaining("for this task only") });
    expect(en.sending(looks, "Codex", null, "read").note).toBe("");
    expect(en.sending({ ...open, ceiling: "edit" }, "DSH", null, "edit").body).toEqual({ accept_gaps: true }); // a limit that does not hold is still said
  });
  it("does not offer a level its computer cannot run", () => {
    expect(["read", "edit", "edit_net", "full"].map((l) => en.usable(old, l as Level))).toEqual([true, true, true, false]);
    expect(en.usable(agent({ gaps: { read: [], edit: [], edit_net: [] } }), "full")).toBe(false);
    expect(en.usable(agent({ gaps: {} }), "full")).toBe(true); // no computer reports it yet
    expect(en.sending(old, "Codex", "full", "edit")).toMatchObject({ blocked: true, agrees: false });
    expect(en.sending(old, "Codex", null, "edit")).toMatchObject({ body: { accept_gaps: true }, note: expect.stringContaining("too old") });
  });
});

it("a level's note tells an open limit from an accepted one, and what a read-only agent may still do", () => {
  expect(en.levelNote(open, "edit")).toMatch(/network.*asked the first time/);
  expect(en.levelNote({ ...open, accepted: { edit: ["network"] } }, "edit")).toMatch(/You agreed/);
  expect(en.levelNote(agent({ gaps: { ...none, read: ["write"] } }), "read")).toContain("may still change files");
  expect([en.levelNote(open, "full"), en.levelNote(open, "edit_net"), en.levelNote(old, "edit")]).toEqual(["", "", ""]);
  expect(en.levelNote(old, "full")).toContain("Upgrade");
});

it("lists what was agreed to, level by level, whether or not the limit is missing today", () => {
  expect(en.acceptedLevels(open)).toEqual([]);
  expect(en.acceptedLevels(agent({ accepted: { edit_net: ["write"], edit: ["write", "network"], read: [] } }))).toEqual([
    { level: "edit", text: "commands it runs may write outside the project; commands it runs can still reach the network" },
    { level: "edit_net", text: "commands it runs may write outside the project" }]);
});

it("agreeing has a button that says so, in the place of the arrow", () => {
  const draw = (plan: ReturnType<typeof en.sending>) => renderToStaticMarkup(createElement(Fragment, null,
    createElement(parts.Agreement, { plan }), createElement(parts.SendButton, { agrees: plan.agrees, disabled: false, onSend: () => undefined })));
  const asks = draw(en.sending(open, "DSH", null, "edit"));
  expect(asks).toContain("Agree and send");
  expect([asks.includes("agree asks"), asks.includes('aria-label="Send"')]).toEqual([true, false]);
  const plain = draw(en.sending(agent(), "DSH", null, "edit"));
  expect([plain.includes('aria-label="Send"'), plain.includes("Agree")]).toEqual([true, false]);
});

it("names the buttons by what they do", () => {
  const item: InboxItem = { kind: "permission", run_id: "r", task_id: "t", actions: [], permission: waits("above_ceiling", "full", "edit") };
  const act = (path: string, body?: Record<string, unknown>) => en.permissionLabel({ id: "?", method: "POST", path, body }, item);
  expect([act("/api/live/tasks/t/permission", { decision: "allow" }), act("/api/live/tasks/t/permission", { decision: "lower" })]).toEqual(["Allow", "Do it with “Change code”"]);
  expect([act("/api/live/tasks/t/retry", { permission_level: "edit_net" }), act("/api/live/tasks/t/retry", {}), act("/api/live/tasks/t/drop")]).toEqual(["Allow and go on", null, null]);
  const more = (path: string, body?: Record<string, unknown>) => en.givesMore({ id: "?", method: "POST", path, body });
  expect([more("/t/permission", { decision: "allow" }), more("/t/retry", { permission_level: "full" }), more("/t/permission", { decision: "lower" }), more("/t/retry", {}), more("/t/drop")]).toEqual([true, true, false, false, false]);
});

it("says why a task waits: above the ceiling, a limit that does not hold, both, or a computer that cannot", () => {
  const text = (reason: string, level: Level, ceiling: Level, gaps?: string[]) => en.waitingText(waits(reason, level, ceiling, gaps).waiting!, "Codex");
  expect(text("above_ceiling", "edit_net", "edit")).toMatch(/limited to “Change code”.*this task only/);
  expect(text("not_guaranteed", "edit", "edit_net", ["network"])).not.toContain("limited to");
  expect(text("above_ceiling", "edit_net", "edit", ["write"])).toMatch(/this task only.*outside the project/);
  expect(text("worker_outdated", "full", "full")).toContain("upgrade");
  expect(text("not_supported", "edit", "edit_net")).toMatch(/cannot run.*another agent/);
});

it("quotes what the agent asked for, and says that it goes on from there", () => {
  const needs = { level: "edit_net" as const, reason: "npm install needs the registry" };
  expect(en.needsText(needs, "Codex", "edit_net")).toMatch(/“npm install needs the registry”[^]*goes on from where it stopped/);
  expect(en.needsText(needs, "Codex", "edit_net")).not.toContain("above its limit");
  expect(en.needsText(needs, "Codex", "edit")).toContain("above its limit");
  expect(en.needsText(needs, "Codex", "edit_net", [])).not.toContain("not every limit");
  expect(en.needsText(needs, "Codex", "edit_net", ["write"])).toMatch(/not every limit.*outside the project/);
});

it("a task that waits for permission is not shown as merely queued", () => {
  expect(en.permissionStatus({ status: "QUEUED", permission: waits("above_ceiling", "full", "edit") })).toContain("permission");
  expect(en.permissionStatus({ status: "QUEUED", permission: waits("worker_outdated", "full", "full") })).toBe("Cannot start now");
  expect(en.permissionStatus({ status: "RUNNING", permission: waits("above_ceiling", "full", "edit") })).toBeNull();
  expect(en.permissionStatus({ status: "NEEDS_DECISION", permission: { level: "edit", waiting: null, ran: null, needs: { level: "edit_net", reason: "" } } })).toContain("Stopped");
});

it("the details say what was not held, and when an old version ignored the level", () => {
  const ran = (more: object): TaskPermission => ({ level: "edit", waiting: null, needs: null, ran: { level: "edit", ...more } });
  expect(en.ranText(ran({ gaps: ["network"] }))).toMatch(/Ran with “Change code”.*Not every limit held.*network/);
  expect(en.ranText(ran({ gaps: ["unknown"], not_applied: true }))).toContain("its own settings");
  expect(en.ranText({ ...ran({ gaps: [] }), level: "edit_net" })).toContain("Next: “Change code, with network”");
});

it("takes the usual level from the kind of task", () => {
  expect([en.defaultLevel("REVIEW"), en.defaultLevel("implement"), en.defaultLevel("REVIEW", "workspace-write"), en.defaultLevel("IMPLEMENT", "read-only")]).toEqual(["read", "edit_net", "edit_net", "read"]);
});

it("a task that is there already keeps its level; one nobody named stays within the ceiling", () => {
  const task = (spec: object, level?: Level) => ({ target_agent: "a", spec: { objective: { summary: "" }, task_type: "IMPLEMENT", ...spec }, ...(level ? { permission: { level, waiting: null, needs: null, ran: null } } : {}) }) as unknown as TaskDetail["task"];
  const low = agent({ ceiling: "edit" });
  expect(en.levelOf(task({ permission_level: "edit_net" }, "edit_net"), low)).toBe("edit_net");
  expect(en.levelOf(task({}, "edit_net"), low)).toBe("edit");
  expect([en.levelOf(task({}), low), en.levelOf(task({}), null), en.levelOf(task({ sandbox_mode: "read-only" }), low)]).toEqual(["edit", "edit_net", "read"]);
});

it("uses no internal words in either language", () => {
  const internal = /edit_net|sandbox|read-only|workspace|\bgaps?\b|ceiling|\bbrain\b|broker|worker|沙箱|缺口|档位/i;
  const shown = [...source.matchAll(/T\((["`])(.*?)\1, (["`])(.*?)\3\)|\["([^"]+)", "([^"]+)"\]/g)].flatMap((m) => [m[2], m[4], m[5], m[6]]).filter(Boolean) as string[];
  expect(shown.length).toBeGreaterThan(40);
  expect(shown.map((s) => s.replace(/\$\{[^}]*\}/g, "")).filter((s) => internal.test(s))).toEqual([]);
  for (const text of [zh, en]) for (const level of zh.LEVELS) expect(`${text.levelName(level)}${text.levelAllows(level)}`).not.toMatch(internal);
});

it("says how the limits can be made to hold only where that is known to help", () => {
  expect(en.sandboxHint("claude_code", "linux", ["write", "network"])).toContain("sudo apt install bubblewrap socat");
  expect([en.sandboxHint("claude_code", "windows", ["write"]), en.sandboxHint("codex", "linux", ["write"]), en.sandboxHint("claude_code", "linux", ["unknown"]), en.sandboxHint("claude_code", "linux", [])]).toEqual(["", "", "", ""]);
});

describe("the level in one project", () => {
  it("a line that only reads is the lowest stop, whatever the ceiling; no line is no level", () => {
    expect([en.levelHere("read-only", "full"), en.levelHere("worktree-rw", "full"), en.levelHere("read-write", "edit"), en.levelHere(undefined, "full")]).toEqual(["read", "full", "edit", null]);
  });
  it("work on code is not sent to an agent the server would refuse it for", () => {
    expect(en.sending(agent({ looks: true }), "Codex", null, "edit")).toMatchObject({ blocked: true, agrees: false, body: {}, note: expect.stringContaining("Raise its permission") });
    expect(en.sending(agent({ looks: true }), "Codex", null, "read")).toMatchObject({ blocked: false, note: "" });
  });
});
