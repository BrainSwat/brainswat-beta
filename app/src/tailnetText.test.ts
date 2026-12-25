import { beforeAll, describe, expect, it, vi } from "vitest";
import type { MachineNode, Tailnet, TailnetAsking, TailnetHost, TailnetPeer, Worker } from "./types";

vi.hoisted(() => Object.assign(globalThis, { localStorage: { getItem: () => "en" }, navigator: { language: "en", userAgent: "", platform: "" }, document: { documentElement: { dataset: {} } } }));
let text: typeof import("./tailnetText");
let net: typeof import("./Network"), model: typeof import("./model");
beforeAll(async () => { [text, net, model] = await Promise.all([import("./tailnetText"), import("./Network"), import("./model")]); }, 60_000);

type Part = { [K in keyof Tailnet]?: Tailnet[K] extends unknown[] | null ? Tailnet[K] : Partial<Tailnet[K]> };
const doc = ({ tailscale, install, entrance, ...rest }: Part = {}): Tailnet => ({
  enabled: true, peers: [], peers_at: "2026-12-25T10:00:00Z", looking: false, asking: null, requests: [], hosts: [], helpers: [], ...rest,
  tailscale: { state: "online", detail: "", account: "name@example.com", computer: "laptop", ip: "100.64.0.1", login_url: null, command: null, ...tailscale },
  install: { supported: true, running: false, step: null, percent: null, reason: null, message: null, download_bytes: 0, download_page: "", ...install },
  entrance: { state: "on", address: null, reason: null, firewall: "ok", ...entrance },
} as Tailnet);
const peer = (id: string, more: Partial<TailnetPeer> = {}): TailnetPeer => ({ id, name: id, os: "windows", online: true, same_user: true, brainswat: { instance_id: `i-${id}`, version: "0.6.0" }, relation: "none", ...more });
const host = (state: TailnetHost["state"], more: Partial<TailnetHost> = {}): TailnetHost => ({ instance_id: "i-a", name: "desktop", node_id: "laptop", state, since: "2026-12-25T10:00:00Z", reason: null, version: "0.6.0", version_differs: false, tasks: [], ...more });
const asking = (state: TailnetAsking["state"], more: Partial<TailnetAsking> = {}): TailnetAsking => ({ peer_id: "a", name: "desktop", code: "482913", state, reason: null, expires_at: 1_798_000_000, ...more });
const firewall = { state: "waiting", reason: "firewall", firewall: "missing" } as const;

it("shows one step at a time, the first that is missing", () => {
  const at = (part: Part, asked = false) => text.stageOf(doc(part), asked);
  expect(at({ enabled: false, tailscale: { state: "not_installed" } })).toBe("install");
  expect(at({ tailscale: { state: "not_installed" }, install: { running: true, step: "download" } })).toBe("installing");
  expect(at({ enabled: false })).toBe("off");
  expect(at({ enabled: false, tailscale: { state: "userspace" } })).toBe("halted"); // it could not be switched on
  expect(at({ tailscale: { state: "needs_login" } })).toBe("signin");
  expect(at({ tailscale: { state: "needs_login" } }, true)).toBe("signing");
  expect(at({ tailscale: { state: "needs_login", login_url: "https://login.example.com" } })).toBe("signing");
  expect(at({ enabled: false, tailscale: { state: "starting" } })).toBe("halted"); // not read yet: no button that may be wrong
  for (const state of ["stopped", "starting", "offline", "needs_approval", "error"] as const) expect(at({ tailscale: { state } })).toBe("halted");
  expect(at({})).toBe("ready");
  expect(at({ entrance: firewall, install: { running: true, step: "firewall" } })).toBe("ready"); // the question of the firewall is no installation
});

it("reads often only while something goes on", () => {
  expect([doc(), doc({ asking: asking("denied") }), doc({ tailscale: { state: "stopped" } })].map((d) => text.underWay(d))).toEqual([false, false, false]);
  expect([host("connected"), host("leaving")].map((h) => text.underWay(doc({ hosts: [h] })))).toEqual([false, true]);
  expect([doc({ looking: true }), doc({ asking: asking("waiting") }), doc({ asking: asking("pairing") }), doc({ install: { running: true } }), doc({ tailscale: { state: "starting" } })].map((d) => text.underWay(d))).toEqual([true, true, true, true, true]);
});

it("says how far the download is, and its size once that is known", () => {
  const at = (install: Partial<Tailnet["install"]>) => text.jobText(doc({ install: { running: true, step: "download", ...install } }).install).text;
  expect([at({}), at({ percent: 40, download_bytes: 180_355_072 })]).toEqual(["Downloading Tailscale", "Downloading Tailscale 40% of 172 MB"]);
});

it("has words for what the server says about Tailscale, also for a code it does not know", () => {
  expect(["permission", "a_new_code", "Already a sentence.", ""].map(text.detailText)).toEqual([expect.stringMatching(/^Only an administrator/), expect.stringMatching(/^Tailscale cannot be used now/), "Already a sentence.", ""]);
});

it("behind the firewall it says which direction works, asks Windows, and tells what came of it", () => {
  expect(text.entranceText(doc())).toBeNull();
  const shut = (install: Partial<Tailnet["install"]> = {}) => text.entranceText(doc({ entrance: firewall, install }))!;
  expect(shut()).toMatchObject({ tone: "wait", allow: true, text: expect.stringMatching(/can join others, but others cannot/), todo: expect.stringContaining("administrator") });
  expect(shut({ running: true, step: "firewall" })).toMatchObject({ tone: "run", todo: expect.stringMatching(/Windows Command Processor.*taskbar/) });
  expect(shut({ reason: "declined" })).toMatchObject({ allow: true, todo: expect.stringContaining("nothing was changed") });
  expect(shut({ reason: "failed", message: "code 5" }).todo).toBe("That did not work. Try again. code 5");
  expect(text.jobFailed(doc({ install: { reason: "download_failed", message: "ConnectError: x" } }).install)).toMatch(/^The download failed/);
  expect(shut({ reason: "download_failed" }).todo).toContain("administrator"); // that was the installation
  expect(text.entranceText(doc({ entrance: { state: "waiting" } }))!.allow).toBeUndefined();
});

it("offers to join only computers of the same account that answer, and one that works for this computer too", () => {
  const groups = text.peerGroups({
    peers_at: "2026-12-25T10:00:00Z", peers: [peer("silent", { brainswat: null }), peer("asleep", { relation: "helper", online: false }), peer("a"), peer("helps", { relation: "helper" }), peer("host", { relation: "host" }), peer("known"), peer("removed"), peer("quiet", { brainswat: null }), peer("away", { online: false }), peer("phone", { os: "iOS", brainswat: null }), peer("stranger", { same_user: false })],
    hosts: [host("connected", { instance_id: "i-known" }), host("removed", { instance_id: "i-removed" }), host("unreachable", { instance_id: "i-x", name: "silent" })],
  });
  expect(Object.values(groups).map((g) => g.map((p) => p.id))).toEqual([["a", "helps", "removed"], ["quiet"], ["away"]]);
  expect(text.peersHint(doc({ peers: [peer("a")] }))).toMatch(/^Press Join and this computer works for that one\. .* press Join over there/);
  expect(text.peersHint(doc({ hosts: [host("connected")] }))).toContain("press Join over there");
  expect([text.peersHint(doc()), text.peersHint(doc({ peers_at: null, peers: [peer("a", { brainswat: null })] }))]).toEqual([expect.stringMatching(/^No other computer was found/), "Looking…"]);
});

it("shows the code only once the other computer has it, and every end can be put away", () => {
  expect(text.askingText(asking("waiting", { code: "" }))).toEqual({ tone: "run", text: "Contacting desktop" });
  expect(text.askingText(asking("waiting"))).toMatchObject({ code: "482913", text: expect.stringContaining("On desktop") });
  for (const end of [asking("denied"), asking("expired"), ...["no_answer", "refused", "too_many", "other_user", "something_new", null].map((reason) => asking("failed", { reason }))]) {
    const says = text.askingText(end);
    expect(says).toMatchObject({ ended: true, text: expect.stringContaining("desktop") });
    expect(says.code).toBeUndefined();
    expect(says.text).not.toMatch(/_|null/); // the server's codes stay out of sight
  }
});

describe("computers that are paired", () => {
  it("says how this one stands with a computer it works for", () => {
    expect(text.hostText(host("connected"))).toEqual({ tone: "ok", text: "Connected" });
    expect(text.hostText(host("unreachable", { reason: "offline" }))).toMatchObject({ tone: "wait", text: expect.stringMatching(/^Out of reach since .*; it reconnects by itself$/), todo: "It is off or has no network." });
    expect(text.hostText(host("removed", { reason: "node_retired" }))).toEqual({ tone: "off", text: "It has removed this computer" });
    expect(text.hostText(host("leaving", { tasks: [{ task_id: "t", title: "T", project: "p" }] })).todo).toContain("work in hand");
    expect(text.hostText(host("leaving", { reason: "offline" })).todo).toContain("can be told");
    for (const reason of ["refused", "credentials", "error", "something_new", null]) expect(text.hostText(host("failed", { reason })).todo).not.toMatch(/_|null/);
  });
  it("switching off keeps the pairings, and warns when work is cut off", () => {
    const busy = [host("connected", { tasks: [{ task_id: "t", title: "T", project: "p" }] })];
    expect(text.offQuestion({ hosts: [] })).toMatchObject({ danger: false, text: expect.not.stringContaining("cut off") });
    expect(text.offQuestion({ hosts: busy })).toMatchObject({ danger: true, text: expect.stringContaining("cut off") });
    expect(text.pausedText({ hosts: [...busy, host("removed", { name: "gone" })], helpers: [{ node_id: "n", instance_id: "i", name: "tower" }] })).toBe("The pairing with desktop, tower is kept and paused.");
  });
});

it("the network check and the cards agree with it", () => {
  const { networkFindings } = net, { availability, cannotPlan, elsewhere, headline, nameAt } = model;
  const report = { network_mode: "local", public_route_preserved: true, remediation: null, tailscale: { state: "online", detail: "", restart_hint: "" } };
  const away = [{ node_id: "tower", node_status: "OFFLINE", is_embedded: false }];
  expect(networkFindings(report, away, doc()).map((f) => f.text)).toEqual(["Other computers connect through Tailscale.", "tower is not connected"]);
  expect(networkFindings(report, [], doc({ entrance: firewall }))[0]).toMatchObject({ tone: "wait", todo: expect.stringContaining("Connections") });
  expect(networkFindings(report, [], doc({ enabled: false }))[0]!.text).toContain("Tailscale is not needed");
  const agent = { id: "a", kind: "agent", name: "A" }, off = { agent_id: "a", node_id: "tower", node_status: "OFFLINE" } as Worker;
  expect([availability(agent, off, [] as MachineNode[], true)?.text, availability(agent, off, [])?.text]).toEqual(["Offline: the orchestrator's computer (tower)", "Offline"]);
  const nodes = [{ node_id: "tower", is_embedded: false }, { node_id: "laptop", is_embedded: true }] as MachineNode[];
  expect([elsewhere("tower", nodes), elsewhere("laptop", nodes), elsewhere(undefined, nodes)]).toEqual(["tower", null, null]);
  expect([nameAt("Codex", "tower"), nameAt("Codex (tower)", "tower"), nameAt("Codex", null)]).toEqual(["Codex (tower)", "Codex (tower)", "Codex"]);
  const far = { no_planner: { code: "cannot_plan_elsewhere", text: "It cannot." } } as Worker;
  expect([cannotPlan(far, false), cannotPlan(far, true), cannotPlan(undefined, false)]).toEqual(["It cannot.", "", ""]);
  expect(headline({ kind: "tailnet_request", run_id: null, task_id: null, actions: [], name: "desktop", code: "482913" })).toBe("desktop wants to work for this computer");
});
