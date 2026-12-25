import { beforeAll, expect, it, vi } from "vitest";
import type { SignInNow, SignIns } from "./signIn";
import type { Brain, InboxItem, MachineNode, Tool, Worker } from "./types";

const kept = { now: "en" };
let sign: typeof import("./signIn"), model: typeof import("./model");
const load = async (lang: string) => { kept.now = lang; vi.resetModules(); sign = await import("./signIn"); model = await import("./model"); };
beforeAll(async () => {
  Object.assign(globalThis, { localStorage: { getItem: () => kept.now, setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
  await load("en");
});

const tool = (executor_type: string, login_state?: string): Tool => ({ name: executor_type, executor_type, binary: executor_type, version: "1", available: true, login_state });
const node = (tools: Tool[], more: Partial<MachineNode> = {}) => ({ node_id: "n", node_status: "ONLINE", is_embedded: true, discovered_tools: tools, configured_executors: [], executors: [], ...more }) as unknown as MachineNode;
const worker = (executor_type: string) => ({ agent_id: "a", executor_type, node_id: "n", node_status: "ONLINE", health: "READY" }) as Worker;
const paused = (paused_reason: string) => ({ kind: "executor_paused", run_id: null, task_id: null, agent_id: "a", actions: [], paused_reason, sort_at: "2026-01-02T00:00:00Z" }) as InboxItem;

const all = (now: Partial<SignInNow> | null, here = true): SignIns => ({ here, why_not: here ? "" : "Not from this browser", clis: Object.fromEntries(
  [["claude_code", "claude auth login", "claude auth login"], ["codex", "codex login", "codex login --device-auth"], ["dsh", "dsh web", ""], ["opencode", "opencode auth login", ""], ["later", "later login", ""]].map(([cli, command, without]) =>
    [cli, { command: command!, without_browser: without!, terminal_only: cli === "opencode", now: now && { way: "page", state: "waiting", reason: "", said: "", opened: true, can_reopen: true, link: null, ...now } }])) });
const does = (v: ReturnType<typeof sign.signInView>) => v!.presses.map((p) => p.does);

it("a signed-out agent is not ready, whichever CLI it runs on, and one whose state is unknown is left alone", () => {
  const entity = { id: "a", kind: "agent", name: "Codex", agent_id: "a" };
  const line = (state: string | undefined, more = {}) => model.agentCard(entity, worker("codex"), undefined, [], [], [node([tool("agy", "logged_out"), tool("codex", state)], more)]).lines[0]!.text;
  expect([line("logged_out"), line("logged_in"), line("unknown"), line(undefined)]).toEqual(["Not signed in, so it cannot work yet", "Ready", "Ready", "Ready"]);
  expect(sign.signInNeed(worker("codex"), [node([tool("codex", "logged_out")], { node_status: "OFFLINE" })])).toBeNull();
  expect(sign.signInNeed(undefined, [node([tool("codex", "logged_out")])])).toBeNull();
});

it("a sign-in its service refuses asks for a new one, and says how to go on", () => {
  const nodes = [node([tool("codex", "logged_in")])];
  for (const said of ["Codex requires CLI login.", "Codex authentication failed. Check CLI login credentials.", "DeepSeek refused the sign-in or API key."]) {
    expect(sign.signInNeed(worker("codex"), nodes, [paused(said)])?.refused).toBe("2026-01-02T00:00:00Z");
    expect([sign.refusedText(paused(said)), model.headline(paused(said)).startsWith("Paused: its sign-in")]).toEqual([expect.stringContaining("press Resume"), true]);
  }
  // A project's own failing test may use the same words: that says nothing about the agent's sign-in.
  const task = { ...paused(""), kind: "failed_exhausted", reason: { summary: "Codex authentication failed. Check CLI login credentials.", blockers: ["authentication failed"] } } as InboxItem;
  for (const item of [paused("Tests failed"), paused("Three consecutive environment failures. Latest: SSH key authentication failed (host)"), task]) {
    expect([sign.signInNeed(worker("codex"), nodes, [item]), sign.refusedText(item)]).toEqual([null, null]);
  }
  const at = "2026-01-02T00:00:00Z";
  expect(sign.signInView("codex", all(null), null, at)!.presses[0]).toMatchObject({ does: "start", label: "Sign in again" });
  expect(sign.signInView("codex", all({ state: "done" }), null, at)!.text).toContain("Press Resume");
  // Until it is resumed the pause is still there, but the new sign-in is not called refused.
  const since = (signed_in_at: string) => { const a = all(null); a.clis.codex!.signed_in_at = signed_in_at; return sign.signInView("codex", a, null, at)!; };
  expect([since("2026-01-02T00:01:00Z").presses, since("2026-01-02T00:01:00Z").text.includes("Signed in again")]).toEqual([[], true]);
  expect(does(since("2026-01-01T00:00:00Z"))).toEqual(["start"]);
});

it("an orchestrator stopped by its sign-in is no ready agent: it asks for the sign-in, then goes on", () => {
  const entity = { id: "a", kind: "agent", name: "Claude Code", agent_id: "a", brain_id: "b" };
  const item = (reason: string) => ({ kind: "brain_stalled", run_id: null, task_id: null, brain_id: "b", actions: [], reason, paused_reason: "API Error: 401", sort_at: "2026-01-02T00:00:00Z" }) as InboxItem;
  const nodes = [node([tool("codex", "logged_in")])];
  expect([sign.signInNeed(worker("codex"), nodes, [item("sign_in")])?.refused, sign.signInNeed(worker("codex"), nodes, [item("stopped")])]).toEqual(["2026-01-02T00:00:00Z", null]);
  expect(["sign_in", "limit", "stopped"].map((r) => model.headline(item(r)))).toEqual(["The orchestrator stopped: its sign-in was not accepted", "The orchestrator is out of quota", "The orchestrator stopped"]);
  const line = (driver_state: string, more = {}) => model.agentCard(entity, worker("codex"), { brain_id: "b", managed: true, driver_state, ...more } as Brain, [], [], nodes).lines[0]!;
  expect([line("IDLE").tone, line("CIRCUIT_OPEN").tone, line("FAILED").tone, line("FAILED", { quota_resume_at: "2999-01-01T00:00:00Z" }).text.startsWith("Out of quota")]).toEqual(["ok", "wait", "wait", true]);
});

it("one button starts it; while it runs there is the page and a way out; a failure can be tried again", () => {
  const show = (cli: string, now: Partial<SignInNow> | null) => sign.signInView(cli, all(now), null);
  expect([show("codex", null)!.presses, show("codex", null)!.text]).toEqual([[{ does: "start", label: "Sign in", main: true }], ""]);
  expect(show("codex", null)!.key!.ask).toContain("CC Switch");
  expect(does(show("codex", { state: "starting" }))).toEqual(["cancel"]);
  const waiting = show("codex", { link: "https://x" });
  expect([does(waiting), waiting!.text.includes("is open in the browser"), waiting!.stuck]).toEqual([["link", "cancel"], true, true]);
  // No browser could be opened: that is not claimed, and the link is the main button.
  const unopened = show("codex", { link: "https://x", opened: false });
  expect([unopened!.text.includes("is open"), unopened!.presses[0]!.main]).toEqual([false, true]);
  // DeepSeek's page has a token in its address: it is only opened again from there.
  expect([does(show("dsh", {})), show("dsh", {})!.text.includes("add an API key")]).toEqual([["reopen", "cancel"], true]);
  const failed = show("codex", { state: "failed", reason: "network", said: "connection refused" });
  expect([does(failed), failed!.more, failed!.tone]).toEqual([["start", "terminal", "close"], "It says: “connection refused”", "bad"]);
  expect(show("codex", { state: "failed", reason: "terminal", said: "No terminal" })).toMatchObject({ commands: ["codex login"], presses: [{ does: "start" }, { does: "close" }] });
  expect(show("codex", { state: "failed", reason: "something new" })!.text).toBe("The sign-in was not completed.");
  expect(does(show("opencode", { way: "terminal", state: "failed", reason: "terminal" }))).toEqual(["start", "close"]);
  expect([show("later", null)!.key, show("unknown", null)]).toEqual([null, null]); // one with an entry on the server only still has its button
});

it("an agent that talks ACP goes by its program: WorkBuddy is signed in, OpenCode never asks for it", () => {
  const buddy = { ...tool("acp", "logged_out"), binary: "codebuddy" };
  const open = { ...tool("acp"), binary: "opencode" };
  const runs = (command: string[] | undefined, tools: Tool[], items: InboxItem[] = []) =>
    sign.signInNeed(worker("acp"), [node(tools, { configured_executors: [{ agent_id: "a", executor_type: "acp", command }] })], items);
  expect(["codebuddy", "/opt/bin/codebuddy", "C:\\npm\\codebuddy.cmd"].map((program) => runs([program, "--acp"], [open, buddy])?.cli)).toEqual(["codebuddy", "codebuddy", "codebuddy"]);
  expect([runs(["opencode", "acp"], [open, buddy]), runs(undefined, [buddy]), sign.signInNeed(worker("acp"), [node([buddy])])]).toEqual([null, null, null]);
  const said = "WorkBuddy is not signed in, or its sign-in no longer works. On its computer, run `codebuddy` in a terminal";
  expect(runs(["codebuddy", "--acp"], [{ ...buddy, login_state: "logged_in" }], [paused(said)])).toMatchObject({ cli: "codebuddy", refused: "2026-01-02T00:00:00Z" });
  // The card says it once, in the same words as for the others, also while the agent itself reports that it cannot work.
  const entity = { id: "a", kind: "agent", name: "WorkBuddy", agent_id: "a" };
  const ill = { ...worker("acp"), health: "DEGRADED", health_detail: said } as Worker;
  const line = (state: string) => model.agentCard(entity, ill, undefined, [], [], [node([{ ...buddy, login_state: state }], { configured_executors: [{ agent_id: "a", executor_type: "acp", command: ["codebuddy"] }] })]).lines.map((l) => l.text);
  expect([line("logged_out"), line("unknown")]).toEqual([["Not signed in, so it cannot work yet"], ["Not signed in"]]);
});

it("WorkBuddy signs in in a terminal window, and what it asks first is said beforehand", () => {
  const clis = (now: Partial<SignInNow> | null, here = true) => { const a = all(now, here); a.clis.codebuddy = { command: "codebuddy", without_browser: "", terminal_only: true, now: a.clis.codex!.now }; return a; };
  const show = (now: Partial<SignInNow> | null) => sign.signInView("codebuddy", clis(now), null)!;
  expect([does(show(null)), show(null).key!.text.includes("CODEBUDDY_API_KEY")]).toEqual([["start"], true]);
  expect(show({ way: "terminal" }).text).toMatch(/^Sign in in the terminal window that opened\. The first time it asks whether to trust its folder.* This page then updates by itself\.$/);
  expect(show({ way: "terminal", state: "failed", reason: "terminal", said: "No terminal" })).toMatchObject({ commands: ["codebuddy"], more: expect.stringContaining("empty folder") });
  expect(sign.signInView("codebuddy", clis(null), "win-1")).toMatchObject({ commands: ["codebuddy"], more: expect.stringContaining("empty folder") });
  expect(sign.signInView("codebuddy", clis(null, false), null)).toMatchObject({ presses: [], more: expect.stringContaining("empty folder") });
});

it("on another computer, or from a browser elsewhere, it says what to run there instead of a button", () => {
  const there = sign.signInView("codex", all({ state: "waiting" }), "win-1")!;
  expect([there.presses, there.commands, there.text.includes("win-1"), there.more !== ""]).toEqual([[], ["codex login", "codex login --device-auth"], true, true]);
  // Installed with BrainSwat's own Node.js: that computer names the whole path, which is what works in a terminal there.
  expect(sign.signInView("dsh", all(null), "win-1", "", "C:\\ma\\tools\\node\\bin\\dsh.cmd web")).toMatchObject({ commands: ["C:\\ma\\tools\\node\\bin\\dsh.cmd web"] });
  expect(sign.signInView("dsh", all(null), "win-1")).toMatchObject({ commands: ["dsh web"], more: "" });
  expect(sign.signInView("dsh", all(null, false), null)).toMatchObject({ presses: [], commands: ["dsh web"] });
});

it("every state has words in Chinese too, without a stray space or an English sentence", async () => {
  await load("zh");
  for (const state of ["starting", "waiting", "checking", "done", "opened", "failed"] as const) for (const way of ["page", "terminal"] as const) {
    const v = sign.signInView("dsh", all({ state, way, reason: "network", said: "" }), null)!;
    expect(v.text + v.short).toMatch(/^[^A-Za-z]*(API Key)?[^A-Za-z]*$/);
    expect(v.text).not.toMatch(/。 |undefined/);
  }
  expect(sign.signInView("dsh", all({}), null)!.text).toBe("登录页已在浏览器里打开，等你登录。在网页里点「继续」，再点「登录」，或者「添加 API Key」。登录好了这里会自己更新。");
});
