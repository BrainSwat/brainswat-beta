import { beforeAll, describe, expect, it, vi } from "vitest";
import { parseEvent } from "./stream";
import type { Entity, InboxItem, Run, Task, Worker } from "./types";

vi.hoisted(() => {
  Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
});
let model: typeof import("./model");
let api: typeof import("./api");
let project: typeof import("./Project");
let work: typeof import("./TaskWork");
let files: typeof import("./fileKind");
beforeAll(async () => { model = await import("./model"); api = await import("./api"); project = await import("./Project"); work = await import("./TaskWork"); files = await import("./fileKind"); });

const agent = (id: string): Entity => ({ id, kind: "agent", name: id });
const worker = (id: string, remaining?: number): Worker => ({
  agent_id: id, executor_type: "codex", node_id: "n", node_status: "ONLINE", health: "READY",
  account: remaining === undefined ? undefined : { windows: [{ name: "w", remaining_percent: remaining, resets_at: null }] },
});
const task = (id: string, status: string, target: string): Task => ({
  task_id: id, run_id: "r", title: id, status, target_agent: target, attempt_no: 1, updated_at: "",
});
const run = (...tasks: Task[]): Run => ({ run_id: "r", title: "r", status: "ACTIVE", started_at: "", tasks });
const review: InboxItem = { kind: "review", run_id: "r", task_id: "a", task_title: "a", agent_id: "x", actions: [] };

it("takes no agent for an orchestrator whose computer was removed", () => {
  const brain = (stood_down: boolean) => [{ brain_id: "b", revoked_at: null, stood_down }] as import("./types").Brain[];
  const planner = { ...agent("x"), role: "brain", brain_id: "b" };
  expect([model.plansNow(planner, brain(false)), model.plansNow(planner, brain(true))]).toEqual([true, false]);
});

describe("agent card", () => {
  it("names what runs, and is idle only when nothing concerns it", () => {
    expect(model.agentCard(agent("x"), worker("x"), undefined, [run(task("a", "RUNNING", "x"))], []).lines)
      .toEqual([{ tone: "run", text: "a" }]);
    expect(model.agentCard(agent("x"), worker("x"), undefined, [], []).lines).toEqual([{ tone: "ok", text: "Ready" }]);
  });
  it("shows a task that waits for the operator once, as something to settle", () => {
    const view = model.agentCard(agent("x"), worker("x"), undefined, [run(task("a", "IN_REVIEW", "x"))], [review]);
    expect(view.items).toEqual([review]);
    expect(view.lines).toEqual([]);
  });
  it("says offline when no machine reports the agent", () => {
    expect(model.agentCard(agent("x"), undefined, undefined, [], []).lines[0]!.tone).toBe("off");
  });
});

describe("quota", () => {
  it("names the windows in words, and leaves a name it does not know", () => {
    expect(["5h", "weekly", "Gemini 5h", "300m", "Team credits"].map(model.windowName)).toEqual(["5 hours", "weekly", "Gemini 5 hours", "300 minutes", "Team credits"]);
  });
  it("takes the tightest window, and of model groups the best one", () => {
    const at = (name: string, remaining_percent: number, group?: string) => ({ name, remaining_percent, group, resets_at: null });
    expect(model.tightestWindow({ windows: [at("5h", 40), at("week", 12)] })!.name).toBe("week");
    expect(model.tightestWindow({ windows: [at("a5", 100, "A"), at("aw", 29, "A"), at("b5", 0, "B")] })!.name).toBe("aw");
    expect(model.tightestWindow(undefined)).toBeNull();
  });
  it("never calls an agent without quota ready", () => {
    expect(model.agentCard(agent("x"), worker("x", 0), undefined, [], []).lines).toEqual([{ tone: "wait", text: "Out of quota" }]);
  });
  it("counts a window whose reset has passed as full again", () => {
    expect(model.leftOf({ name: "w", remaining_percent: 0, resets_at: "2020-01-01T00:00:00Z" })).toBe(100);
  });
  it("believes an orchestrator that says its quota is used up", () => {
    const later = new Date(Date.now() + 3_600_000).toISOString();
    const brain = { brain_id: "b", quota_resume_at: later } as import("./types").Brain;
    expect(model.agentCard(agent("x"), worker("x"), brain, [], []).lines[0]!.tone).toBe("wait");
  });
  it("offers only agents that are free and have quota", () => {
    const names = model.takeovers("x", ["x", "busy", "empty", "free"].map(agent),
      [worker("x", 0), worker("busy", 50), worker("empty", 0), worker("free")], [run(task("a", "RUNNING", "busy"))]);
    expect(names.map((e) => e.id)).toEqual(["free"]);
  });
});

it("reads an event block", () => {
  expect(parseEvent("id: 7\r\nevent: task.created\r\ndata: {\"a\":1}")).toMatchObject({ id: "7", event: "task.created" });
});

it("makes a project ID the Broker takes from any folder name", async () => {
  const { projectIdFrom } = await import("./Start");
  for (const name of ["A second project with a very long name indeed", "x", "项目", "--a--"]) {
    expect(projectIdFrom(name, [])).toMatch(/^[a-z0-9][a-z0-9_-]{1,31}$/);
  }
  expect(projectIdFrom("shop", ["shop"])).toBe("shop-2");
});

it("a check command that stays keeps its name and limits; a new line becomes a required check", () => {
  const old = [{ name: "unit", cmd: "npm test", required: false }];
  expect(project.fromLines(" npm test \n\nnpm run lint", old)).toEqual([old[0], { name: "npm run lint", cmd: "npm run lint", required: true }]);
});

it("only the events a reader cares about are steps of a task", () => {
  const at = { event_id: "e", occurred_at: "", attempt_no: 2 };
  expect(work.step({ ...at, event_type: "task.progress", summary: "Preparing worktree" }, (id) => id)).toBeNull();
  expect(work.step({ ...at, event_type: "task.failed_exhausted" }, (id) => id)?.tone).toBe("wait");
  expect(work.step({ ...at, event_type: "task.leased", payload: { agent_id: "codex" } }, (id) => id)?.text).toContain("codex");
  expect(work.step({ ...at, event_type: "task.needs_decision", summary: "blocked", payload: { digest: { needs_permission: { level: "edit_net", reason: "npm" } } } }, (id) => id)?.text).toContain("with network");
  expect(work.step({ ...at, event_type: "task.needs_decision", summary: "two ways", payload: { digest: {} } }, (id) => id)?.text).toContain("two ways");
});

it("an environment nobody checked is not shown as reachable", () => {
  expect(model.envCard({ id: "e", kind: "env", name: "x" }).lines[0]!.tone).toBe("idle");
  expect(model.envCard({ id: "e", kind: "env", name: "x", status: { state: "FAULT", last_probed_at: "2026-01-01T00:00:00Z" } }).lines[0]!.tone).toBe("wait");
});

it("web pages, pictures and documents can be previewed, code is read in the diff", () => {
  expect(["a/index.html", "b.PNG", "c.docx"].every(files.canShow)).toBe(true);
  expect(files.canShow("src/app.ts")).toBe(false);
});

it("a DeepSeek Harness model is shown by its name, others as they are", () => {
  expect(model.modelName('["deepseek-official","deepseek-v4-pro"]')).toBe("deepseek-v4-pro (deepseek-official)");
  expect(model.modelName("deepseek-flash[1m]")).toBe("deepseek-flash[1m]");
});

it("the same check in two folders stays two checks, and a check edited in place keeps its folder and limit", () => {
  const web = { name: "web", cmd: "npm test", required: false, cwd_relative: "web", timeout_sec: 900 };
  const api = { ...web, name: "api", cwd_relative: "api" };
  expect(project.fromLines("npm test\nnpm test", [web, api])).toEqual([web, api]);
  expect(project.fromLines("npm test\nnpm run test", [web, api])).toEqual([web, { ...api, name: "npm run test", cmd: "npm run test", required: true }]);
  expect(project.fromLines("make lint\nnpm test\nnpm test", [web, api])).toEqual([{ name: "make lint", cmd: "make lint", required: true }, web, api]);
});

it("a model name of one's own is offered only where the server takes it, and an unlisted one shows as such", async () => {
  const { modelChoice } = await import("./AgentMore");
  const claude = { ...worker("x"), available_models: ["opus"], models_exhaustive: false };
  expect(modelChoice("deepseek-chat", claude)).toEqual({ list: ["opus"], own: true, unlisted: true });
  expect(modelChoice("gone", { ...claude, models_exhaustive: true })).toEqual({ list: ["opus"], own: false, unlisted: true });
  expect(modelChoice("", worker("x")).own).toBe(true);
});

it("a prompt equal to the default is stored as empty, so it follows updates", async () => {
  const { promptToStore, LABEL } = await import("./AgentMore");
  expect(promptToStore("Do it.\r\n- well\n", "Do it.\n- well")).toBe("");
  expect(promptToStore("Do it.", "Do it.\n- well")).toBe("Do it.");
  expect(["工作 1", "a_b.c-d", ""].every((l) => LABEL.test(l)) && !LABEL.test("a/b")).toBe(true);
});

it("opening a panel reads again only what can be read, is idle and was not read just now", async () => {
  const { due, failure, readable } = await import("./readings");
  const w = worker("x");
  const node = (supported: boolean) => [{ node_id: "n", executors: [{ ...w, quota_refresh_supported: supported }] }] as never;
  expect(readable(w, node(true))).toEqual(["account", "models"]);
  expect(readable(w, node(false))).toEqual(["models"]);
  expect(readable({ ...w, node_status: "OFFLINE" }, node(true))).toEqual([]);
  const now = Date.now();
  expect(due("models", w, undefined, now)).toBe(true);
  expect(due("models", w, now - 60_000, now)).toBe(false);
  expect(due("models", { ...w, current_load: 1 }, undefined, now)).toBe(false);
  expect(due("account", { ...w, account: { checked_at: new Date(now - 30_000).toISOString() } }, undefined, now)).toBe(false);
  expect(due("account", { ...w, account: { checked_at: new Date(now - 90_000).toISOString() } }, undefined, now)).toBe(true);
  expect(failure("account", new api.ApiError("x", 429, null))).toContain("half a minute");
});

it("DeepSeek Harness has a mark of its own, also when it was added as a general agent, and shows what it used instead of a quota", async () => {
  const look = await import("./Agent");
  const of = (type: string, id: string) => look.productOf({ ...agent(id), provider: { type } });
  expect([of("dsh", "x"), of("acp", "local-dsh-1"), of("acp", "local-opencode-1"), of("acp", "my-dshell")]).toEqual(["dsh", "dsh", "opencode", "acp"]);
  const used = { ...task("a", "ACCEPTED", "x"), usage: { input_tokens: 1200, cache_read_tokens: 30_000, output_tokens: 300 } };
  const batch = { ...run(used, { ...used, target_agent: "y" }), owner_brain_id: "b", brain_usage: { input_tokens: 500 } };
  expect([undefined, "b", "other"].map((brain) => model.tokensUsed([batch], "x", brain))).toEqual([31_500, 32_000, 31_500]); // what it used to plan counts too
  expect([12, 1234, 31_500, 999_700, 2_340_000].map(model.shortCount)).toEqual(["12", "1.2k", "32k", "1.0M", "2.3M"]);
});

describe("balance", () => {
  const at = (state: "ok" | "low" | "empty", ...amounts: string[]) => (minutesAgo = 0) => ({
    state, read_at: new Date(Date.now() - minutesAgo * 60_000).toISOString(),
    amounts: amounts.map((one) => { const [currency = "", amount = ""] = one.split(" "); return { currency, amount }; }),
  });
  const paid = (id: string, balance?: ReturnType<ReturnType<typeof at>>): Worker => ({ ...worker(id), executor_type: "dsh", account: { auth_mode: "api", windows: [], balance } });

  it("writes amounts with their sign, short on the card and whole elsewhere", async () => {
    const { amounts, money } = await import("./balance");
    const cny = (amount: string) => ({ currency: "CNY", amount });
    expect(["110.00", "0.00", "-0.36", "1234567.89", "999.99"].map((a) => money(cny(a)))).toEqual(["¥110.00", "¥0.00", "-¥0.36", "¥1,234,567.89", "¥999.99"]);
    expect([money(cny("12345.67"), true), money(cny("999.99"), true), money({ currency: "EUR", amount: "5.00" })]).toEqual(["¥12,345", "¥999.99", "5.00 EUR"]);
    expect([amounts(at("ok", "CNY 110.00", "USD 2.00")()), amounts(at("empty")())]).toEqual(["¥110.00, $2.00", "0"]);
  });
  it("colours low and empty, and trusts an old reading for neither", async () => {
    const { outOfMoney, toneOf } = await import("./balance");
    expect([at("ok", "CNY 20.00")(), at("low", "CNY 2.00")(), at("empty")(), at("empty")(16), { ...at("ok")(), read_at: "?" }].map((b) => toneOf(b))).toEqual(["good", "low", "empty", "stale", "stale"]);
    expect([outOfMoney({ balance: at("empty")() }), outOfMoney({ balance: at("empty")(16) }), outOfMoney({}), outOfMoney(undefined)]).toEqual([true, false, false, false]);
  });
  it("an agent without money waits, is offered no work, and is ready again with money", () => {
    const text = (balance?: ReturnType<ReturnType<typeof at>>) => model.agentCard(agent("x"), paid("x", balance), undefined, [], []).lines[0]!.text;
    expect([text(at("empty", "CNY 0.00")()), text(at("low", "CNY 2.00")()), text(at("empty")(16)), text()]).toEqual(["No balance left; waits for a top-up", "Ready", "Ready", "Ready"]);
    const names = model.takeovers("x", ["x", "broke", "rich"].map(agent), [worker("x", 0), paid("broke", at("empty")()), paid("rich", at("ok")())], []);
    expect(names.map((e) => e.id)).toEqual(["rich"]);
    expect(model.headline({ ...review, kind: "agent_quota", balance: "empty", resets_at: null })).toBe("No balance left; waits for a top-up");
  });
});

it("every item and every button of the inbox has words of its own", () => {
  const server = Object.values(import.meta.glob("../../src/ma_broker/scheduling/{inbox,memory,timer_rules,task_permission,brain_stall}.py", { query: "?raw", import: "default", eager: true })).join("\n");
  const page = Object.values(import.meta.glob("./{Actions.tsx,model.ts,permissionText.ts}", { query: "?raw", import: "default", eager: true })).join("\n");
  const ids = [...server.matchAll(/(?:_action\(\s*|"actions": \[\s*\{"id": |^\s+\{"id": )"([a-z_]+)"/gm)].map((m) => m[1]!);
  expect(ids).toEqual(expect.arrayContaining(["accept", "wake_brain", "promote_note", "keep_note", "enable_rule", "run_rule_now", "dismiss_fire"]));
  expect(ids.filter((id) => id !== "allow_continue" && !page.includes(`${id}: ["`))).toEqual([]); // allow_continue: permissionLabel
  const kinds = [...server.matchAll(/\*\*base, "kind": "([a-z_]+)"|^\s+"kind": "([a-z_]+)", "run_id"/gm)].map((m) => m[1] ?? m[2]!);
  expect(kinds).toEqual(expect.arrayContaining(["review", "brain_stalled", "memory_suggestion", "timer_rule_disabled", "timer_rule_blocked"]));
  expect(kinds.filter((kind) => !page.includes(`case "${kind}": `))).toEqual([]);
  const item = (kind: string) => model.headline({ kind, run_id: null, task_id: null, actions: [], rule_name: "Nightly" } as Parameters<typeof model.headline>[0]);
  expect([item("timer_rule_disabled"), item("timer_rule_blocked")]).toEqual(["Scheduled work “Nightly” switched itself off", "Scheduled work “Nightly” did not start this time"]);
});

it("DeepSeek Harness says in words what it needs: a Node.js, a sign-in, a balance; other texts are left alone", async () => {
  const { dshNow, dshTrouble } = await import("./dsh");
  const node = (rest: string) => dshTrouble(`DeepSeek Harness needs Node.js 24.22.3 or a later 24, or 26.13.1 or later${rest}`)?.text;
  expect(node("; this computer has 22.14.0. Update Node.js")).toMatch(/Node\.js 24\.22\.3 or a later 24\.x, or 26\.13\.1 or newer; its computer has 22\.14\.0/);
  expect(node(", and this computer has none. Install it")).toMatch(/its computer has none/);
  expect(dshTrouble("The DeepSeek account has no balance left. Top it up at https://platform.deepseek.com/top_up: work goes on")?.title).toBe("No balance left");
  expect(dshTrouble("Claude Code: its account has no balance left. Top it up at its provider.")?.text).toBe("Its account has no balance left. Top it up at its provider, then press Resume.");
  expect(dshTrouble("DeepSeek refused the sign-in or API key.")?.text).toContain("from its card");
  expect(dshTrouble("Task 't1' needs reassignment: DeepSeek Harness has no working sandbox on this computer, so it runs no command at all.")?.text).toContain("No limits");
  expect(dshTrouble("DeepSeek Harness has no working sandbox on this computer, so it cannot run read-only commands and cannot plan.")?.text).toContain("another agent plan");
  expect(dshTrouble("DeepSeek Harness rejects the model or effort set for it: no such model")?.text).toContain("no such model");
  expect(dshTrouble("DeepSeek asks for a newer DeepSeek Harness.")?.title).toBe("Too old");
  expect(dshTrouble("It could not start its BrainSwat tools (ma-broker), so the turn was not run.")?.text).toContain("Let it plan");
  expect([dshTrouble("You are not signed in"), dshTrouble("DeepSeek did not answer properly: 500"), dshTrouble(undefined)]).toEqual([null, null, null]);
  const worker = { agent_id: "d", executor_type: "dsh", node_id: "n", node_status: "ONLINE", health: "OFFLINE", health_detail: "DeepSeek Harness needs Node.js 26.13.1 or later, and this computer has none" };
  expect(dshNow(worker)?.title).toBe("Not usable without Node.js");
  expect([dshNow({ ...worker, executor_type: "codex" }), dshNow({ ...worker, health: "READY" }), dshNow({ ...worker, node_status: "OFFLINE" })]).toEqual([null, null, null]);
  expect(model.headline({ kind: "executor_paused", run_id: null, task_id: null, actions: [], paused_reason: "The DeepSeek account has no balance left" })).toBe("Paused: no balance left");
});

it("what an agent needs from Node.js reads the same for all of them, and says who gets it", async () => {
  const { trouble } = await import("./workbuddy");
  const { nodeComesAlong } = await import("./nodeText");
  const own = "Press Install beside it: BrainSwat gets it a Node.js of its own.";
  const says = (agent: string, rest: string, here = true) => trouble(`${agent} needs Node.js 24.22.3 or a later 24, or 26.13.1 or later${rest}`, here)!;
  for (const rest of [`; this computer has v20.1.0. ${own}`, `, and this computer has none. ${own}`, "; this computer has v20.1.0. Update Node.js from https://nodejs.org, then restart BrainSwat.", ", and this computer has none. Install it from https://nodejs.org"])
    expect(says("WorkBuddy", rest)).toEqual(says("DeepSeek Harness", rest));
  expect(says("WorkBuddy", `, and this computer has none. ${own}`)).toEqual({ install: true, title: "Not usable without Node.js", text: expect.stringMatching(/this computer has none\. Press Install/) });
  // An older BrainSwat on that computer, or a system nodejs.org builds nothing for.
  expect(says("WorkBuddy", ", and this computer has none. Install it from https://nodejs.org", false)).toEqual({ link: "https://nodejs.org/en/download", title: "Not usable without Node.js", text: expect.stringContaining("restart BrainSwat on that computer") });
  const absent = "Not installed. Installing it also gets it a Node.js of its own.";
  expect([trouble(absent), nodeComesAlong(absent, true), nodeComesAlong("Not found in PATH (`dsh`)"), nodeComesAlong(undefined)]).toEqual([null, expect.stringMatching(/^This computer has no Node\.js that fits/), "", ""]);
});

it("WorkBuddy is known among the ACP agents, by its mark, its install name and what it used", async () => {
  const look = await import("./Agent");
  const { cliOf } = await import("./signIn");
  const { paysByUse } = await import("./balance");
  const { isBuddy } = await import("./workbuddy");
  const of = (id: string, name = "") => look.productOf({ ...agent(id), name, provider: { type: "acp" } });
  expect([of("local-codebuddy-1"), of("a1", "WorkBuddy"), of("a2", "Kimi")]).toEqual(["workbuddy", "workbuddy", "acp"]);
  expect([cliOf("acp", "codebuddy"), cliOf("claude_code", "claude")]).toEqual(["codebuddy", "claude_code"]);
  const worker = { agent_id: "b", executor_type: "acp", node_id: "n", node_status: "ONLINE", health: "READY", account: { source: "workbuddy sign-in" } };
  expect([isBuddy(worker), paysByUse(worker), paysByUse({ ...worker, account: undefined })]).toEqual([true, true, false]);
});

it("WorkBuddy says in words what it needs: a sign-in, credits, a Node.js, its own command line", async () => {
  const { buddyTrouble, trouble, troubleNow } = await import("./workbuddy");
  const signIn = "WorkBuddy is not signed in, or its sign-in no longer works. On its computer, run `codebuddy` in a terminal, choose a site and sign in on the page it opens.";
  expect(buddyTrouble(signIn)?.text).toContain("Press Sign in on its card");
  expect(buddyTrouble("The WorkBuddy account has no credits left. Check or add credits on WorkBuddy's website, then go on.")?.title).toBe("No credits left");
  expect(buddyTrouble("missing_prerequisite: WorkBuddy needs Node.js 18.20.8 or later; this computer has v16.1.0. Update Node.js")?.text).toMatch(/18\.20\.8 or newer; its computer has 16\.1\.0/);
  expect(buddyTrouble("WorkBuddy needs Node.js 18.20.8 or later, and this computer has none. Install it")?.text).toContain("has none");
  // Installing is the answer to only one of them.
  expect(buddyTrouble("The WorkBuddy desktop app is on this computer, but the command line inside it cannot take tasks.")).toMatchObject({ install: true });
  expect([buddyTrouble("You are not signed in"), buddyTrouble("WorkBuddy session/prompt failed: overloaded"), buddyTrouble(null)]).toEqual([null, null, null]);
  expect(trouble("The DeepSeek account has no balance left")?.title).toBe("No balance left");
  const worker = { agent_id: "b", executor_type: "acp", node_id: "n", node_status: "ONLINE", health: "DEGRADED", health_detail: signIn, account: { source: "workbuddy sign-in", error: "Not signed in" } };
  expect(troubleNow(worker)?.title).toBe("Not signed in");
  expect([troubleNow({ ...worker, health: "READY" }), troubleNow({ ...worker, node_status: "OFFLINE" }), troubleNow(undefined)]).toEqual([null, null, null]);
  expect(model.headline({ kind: "executor_paused", run_id: null, task_id: null, actions: [], paused_reason: "The WorkBuddy account has no credits left." })).toBe("Paused: no credits left");
});

it("what a command-line tool reports is said in plain words, a command as it is", () => {
  const says = (text: string) => model.activity(text);
  expect(["🔧 read `src/a.py`", "🔧 apply_patch `src/a.py`", "🔧 `read -r x`", "🔧 glob"].map(says)).toEqual(["Reading src/a.py", "Editing src/a.py", "read -r x", "Searching the code"]); // as DeepSeek Harness names them
  expect(says("🔧 MCP `ma-broker.dispatch_single_task`")).toBe("Handing out tasks");
  expect(says("🔧 MCP `ma-broker.get_project_snapshot`")).toBe("Looking at the project");
  expect(says("🔧 `Write` finished")).toBe("Editing files");
  expect(says("🔧 `Read /work/shop/src/cart.py`")).toBe("Reading src/cart.py");
  expect(says("🔧 `npm test`")).toBe("npm test");
  expect(says("❌ `npm test` (exit 1)")).toBe("Did not work: npm test (exit 1)");
  expect(says("💬 I start with the cart.")).toBe("I start with the cart.");
});
