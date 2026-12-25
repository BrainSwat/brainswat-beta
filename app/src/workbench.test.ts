import { beforeAll, describe, expect, it, vi } from "vitest";
import type { Task } from "./types";

vi.hoisted(() => {
  const kept = new Map<string, string>([["bswat-lang", "en"]]);
  Object.assign(globalThis, {
    localStorage: { getItem: (k: string) => kept.get(k) ?? null, setItem: (k: string, v: string) => void kept.set(k, v), removeItem: (k: string) => void kept.delete(k) },
    navigator: { language: "en", userAgent: "", platform: "" }, document: { documentElement: { dataset: {} } },
    location: { reload: () => { throw new Error("the page was loaded again"); } },
  });
});
let theme: typeof import("./Theme");
let network: typeof import("./Network");
let extras: typeof import("./TaskExtras");
beforeAll(async () => { theme = await import("./Theme"); network = await import("./Network"); extras = await import("./TaskExtras"); });

it("keeps a chosen theme, and following the system leaves nothing behind", () => {
  expect(theme.storedTheme()).toBe("system");
  theme.setTheme("light");
  expect([theme.storedTheme(), document.documentElement.dataset.theme]).toEqual(["light", "light"]);
  theme.setTheme("system");
  expect([localStorage.getItem("bswat-theme"), document.documentElement.dataset.theme]).toEqual([null, undefined]);
});

it("switches the language in place: the page is not loaded again and whoever watches is told", async () => {
  const i18n = await import("./i18n");
  const told: string[] = [];
  const stop = i18n.watchLang(() => told.push(i18n.T("中文", "English")));
  i18n.setLang("zh");
  expect([i18n.T("中文", "English"), i18n.lang, document.documentElement.lang, localStorage.getItem("bswat-lang")]).toEqual(["中文", "zh", "zh-CN", "zh"]);
  stop();
  i18n.setLang("en");
  expect([told, i18n.T("中文", "English"), document.documentElement.lang]).toEqual([["中文"], "English", "en"]);
});

describe("network check", () => {
  const report = (network_mode: string, state: string, detail = "", more = {}) => ({
    network_mode, public_route_preserved: true, remediation: null, tailscale: { state, detail, restart_hint: "sudo systemctl restart tailscaled" }, ...more });
  const nodes = [{ node_id: "pc", node_status: "ONLINE", is_embedded: true }, { node_id: "laptop", node_status: "OFFLINE", is_embedded: false }];
  it("is no fault without Tailscale unless other computers come through it", () => {
    for (const state of ["not_installed", "offline", "unavailable"]) expect(network.networkFindings(report("local", state), nodes.slice(0, 1)).map((f) => f.tone)).toEqual(["ok"]);
    expect(network.networkFindings(report("lan", "not_installed"), nodes).map((f) => f.tone)).toEqual(["ok", "wait"]);
    expect(network.networkFindings(report("tailscale", "not_installed"), nodes)[0]).toMatchObject({ tone: "wait", link: "https://tailscale.com/download" });
  });
  it("tells signing in, connecting and restarting apart", () => {
    const todo = (state: string, detail = "") => network.networkFindings(report("tailscale", state, detail), [])[0]!;
    expect(todo("offline", "BackendState=NeedsLogin").todo).toContain("sign in");
    expect(todo("offline", "BackendState=Stopped").todo).toContain("connect");
    expect(todo("offline", "BackendState=Running, Self.Online=false").command).toBe("sudo systemctl restart tailscaled");
    expect(todo("unavailable").command).toBe("sudo systemctl restart tailscaled");
    expect(todo("online").tone).toBe("ok");
    expect(network.networkFindings(report("tailscale", "online", "", { public_route_preserved: false, remediation: "tailscale up --x" }), [])[1]!.command).toBe("sudo tailscale up --x");
  });
});

it("offers to delete an exploration's branch only once it ended and nothing goes on from it", () => {
  const task = (id: string, status: string, more = {}): Task => ({ task_id: id, run_id: "r", title: id, status, target_agent: "x", attempt_no: 1, updated_at: "", ...more });
  const explored = task("a", "ACCEPTED", { explore: true, worktree_branch: "agent/a/1" });
  expect(extras.explorationBranch(explored, [explored])).toEqual({ usedBy: undefined });
  for (const other of [{ ...explored, explore: false }, { ...explored, status: "IN_REVIEW" }, { ...explored, branch_deleted: true }]) expect(extras.explorationBranch(other, [])).toBeNull();
  expect(extras.explorationBranch(explored, [task("b", "RUNNING", { base_from_task: "a" })])?.usedBy?.task_id).toBe("b");
  expect(extras.explorationBranch(explored, [task("b", "ACCEPTED", { base_from_task: "a" })])).toEqual({ usedBy: undefined });
});

describe("the conversation open in a project", () => {
  const talk = (project_id: string, conversation_id: string, more = {}) => ({ conversation_id, project_id, read_only: false, state: "active", unread: 0, ...more }) as unknown as import("./types").Conversation;
  it("is never one of another project, whatever was read last", async () => {
    const { openOn } = await import("./workspace");
    // Right after a switch the list on hand is still the last project's.
    expect(openOn({ a: "talk-a" }, "b", [talk("a", "talk-a")], false)).toEqual({ a: "talk-a", b: null });
    expect(openOn({}, "b", [talk("a", "talk-a"), talk("b", "old", { state: "idle" }), talk("b", "talk-b")], false)).toEqual({ b: "talk-b" });
    expect(openOn({}, "b", [talk("b", "seen", { state: "idle" }), talk("b", "news", { state: "idle", unread: 1 })], false)).toEqual({ b: "news" });
  });
  it("is found again after a look at another project; an empty one makes way for what is going on", async () => {
    const { comeBack, openOn } = await import("./workspace");
    const list = [talk("a", "going"), talk("a", "read-now", { state: "idle" })];
    expect(openOn(comeBack({ a: "read-now" }, "a", false), "a", list, false)).toEqual({ a: "read-now" });
    expect(openOn(comeBack({ a: null, b: null }, "a", false), "a", list, false)).toEqual({ a: "going", b: null });
  });
  it("is found again empty when something is typed in it, also before the conversations were read", async () => {
    const { comeBack, openOn } = await import("./workspace");
    const list = [talk("a", "going")];
    expect(openOn(comeBack({ a: null }, "a", true), "a", list, true)).toEqual({ a: null });
    expect(openOn({}, "a", list, true)).toEqual({ a: null });
  });
});

it("a copied team names the check of every place, not only the first", async () => {
  const { createElement } = await import("react");
  const { renderToStaticMarkup } = await import("react-dom/server");
  const { TeamChecks } = await import("./CopyTeam");
  const check = (folder: string, cmd: string) => ({ folder, source: `${folder}/x`, command: { name: folder, cmd, required: true } });
  const team = { stage: "ready", canvas_id: "c", planner_id: "p", members: [], verification: check("api", "pytest -q") } as unknown as import("./types").Team;
  const draw = (more: object) => renderToStaticMarkup(createElement(TeamChecks, { team: { ...team, ...more } }));
  const both = draw({ source_checks: [check("api", "pytest -q"), check("web", "npm test")] });
  expect([both.includes("pytest -q"), both.includes("npm test"), both.includes("web")]).toEqual([true, true, true]);
  expect(draw({})).toContain("pytest -q");
});
