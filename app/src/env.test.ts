import { describe, expect, it, vi } from "vitest";
import { changed, cutOff, envKind, envState, envUse, envWhere, formOf, found, holdText, isComplete, isHere, runners, toEnv, inUse } from "./env";
import { envCard } from "./model";
import type { Entity } from "./types";

vi.hoisted(() => Object.assign(globalThis, { localStorage: { getItem: () => "en" }, navigator: { language: "en", userAgent: "", platform: "" } }));

const nodes = [{ node_id: "home", is_embedded: true }, { node_id: "lab", is_embedded: false }, { node_id: "laptop", is_embedded: false, tailnet: true }];
const env = (more: Partial<Entity> = {}): Entity => ({ id: "e", kind: "env", name: "x", env_type: "ssh", host: "me@box", ...more });
const at = "2026-12-24T10:00:00Z", later = "2026-12-24T11:00:00Z";
const name = (id: string | undefined) => ({ a: "Claude Code", b: "Codex" })[id ?? ""] ?? "";

describe("can it be used", () => {
  it("a login that is refused is a problem, whatever `state` says, with its reason", () => {
    for (const state of ["IDLE", "FAULT"]) {
      const said = envState({ state, ssh_auth_ok: false, last_probed_at: at, detail: "[via home] TCP box:22 is reachable · ⚠️ SSH key authentication failed (me@box: Permission denied)" });
      expect(said).toEqual({ tone: "wait", text: "Answers, but login fails", why: "SSH key authentication failed (me@box: Permission denied)" });
    }
    expect(envState({ state: "IDLE", ssh_auth_ok: null, last_probed_at: at }).tone).toBe("ok"); // not tried: no container has a login
    expect(envState({ state: "IDLE", ssh_auth_ok: true, last_probed_at: at }).tone).toBe("ok");
    expect(envState({ state: "FAULT", last_probed_at: at, detail: "[via home] refused" })).toMatchObject({ text: "Cannot be reached", why: "refused" });
  });
  it("a check without an answer in time says nothing about the environment", () => {
    const state = (last_probed_at?: string, ok = true) => ({ inventory: { envs: [env({ status: { state: ok ? "IDLE" : "FAULT", last_probed_at } })] } });
    expect(found("e", { probe: { ok: false, last_probed_at: later }, state: state(at) })).toBeNull();
    expect(found("e", { probe: { ok: false }, state: state(at) })).toBeNull();
    expect(found("e", { probe: { ok: false }, state: state() })).toBeNull();
    expect(found("e", { probe: { ok: false, last_probed_at: later } })).toBeNull();
    expect(found("e", { probe: { ok: false, last_probed_at: later }, state: state(later, false) })?.text).toBe("Cannot be reached");
    expect(found("e", { probe: { ok: true, last_probed_at: later }, state: state(later) })?.tone).toBe("ok");
  });
});

describe("what it is and where it runs", () => {
  it("names an older type instead of calling it SSH", () => {
    expect(envWhere(env(), nodes)).toBe("SSH · me@box");
    expect(envWhere(env({ env_type: "local", host: "localhost" }), nodes)).toBe("This computer");
    expect(envWhere(env({ env_type: "local", worker_node_id: "home" }), nodes)).toBe("This computer");
    expect(envWhere(env({ env_type: "local", worker_node_id: "lab" }), nodes)).toBe("Computer lab");
    expect(["tailscale", "k8s", "cloud_sandbox", "new_one"].map((env_type) => envKind({ env_type }, nodes))).toEqual(["Tailscale", "Kubernetes", "Cloud sandbox", "new_one"]);
  });
  it("this computer is one choice, however it is stored", () => {
    expect(["", undefined, "broker-local", "home", "lab"].map((id) => isHere(id, nodes))).toEqual([true, true, true, true, false]);
    for (const bound of ["", "home", "broker-local", "lab"]) expect(runners(bound, nodes).map((r) => r.id)).toEqual(["lab", "laptop"]);
    expect(runners("old", nodes)).toContainEqual({ id: "old", gone: true }); // the binding is still to be seen
  });
  it("an agent on a joined computer reaches only what that computer runs itself", () => {
    expect(cutOff("laptop", env(), nodes)).toBe("laptop");
    expect(cutOff("laptop", env({ worker_node_id: "lab" }), nodes)).toBe("laptop");
    expect(cutOff("laptop", env({ worker_node_id: "laptop" }), nodes)).toBeNull();
    expect([cutOff("lab", env(), nodes), cutOff("home", env(), nodes), cutOff(undefined, env(), nodes)]).toEqual([null, null, null]);
  });
});

describe("saving", () => {
  it("writes only what was changed", () => {
    const stored = [env({ worker_node_id: "lab" }), env({ worker_node_id: "home" }), env({ worker_node_id: "broker-local" }), env({ worker_node_id: "old", port: 2222 }), { id: "e", kind: "env", name: "x", env_type: "local" }];
    for (const one of stored) expect(changed(formOf(one), formOf(one))).toEqual({});
    const start = formOf(stored[3]!);
    expect(changed(start, { ...start, name: " y ", host: "me@other" })).toEqual({ name: "y", host: "me@other" });
    expect(changed(start, { ...start, worker_node_id: "" })).toEqual({ worker_node_id: "" });
    expect(changed(start, { ...start, port: "" })).toEqual({ port: null });
  });
  it("one of an older type can be saved, and keeps its type", () => {
    for (const env_type of ["local", "tailscale", "k8s", "cloud_sandbox"]) {
      const start = formOf({ name: "x", env_type });
      expect(isComplete(start)).toBe(true);
      expect(changed(start, { ...start, work_dir: "/srv" })).toEqual({ work_dir: "/srv" });
    }
    expect([isComplete(formOf({})), isComplete(formOf({ host: "box" })), isComplete(formOf({ env_type: "docker" })), isComplete(formOf({ env_type: "wsl" }))]).toEqual([false, true, false, true]);
    expect(toEnv(formOf({ env_type: "wsl" })).name).toBe("WSL");
    expect(toEnv(formOf({ credential_ref: "box" })).name).toBe("box");
  });
});

describe("who uses it", () => {
  const locks = (holders: object[], waiting: object[] = []) => ({ e: { holders, waiting } });
  it("fits in one line", () => {
    expect(inUse("e", undefined, name)).toBeNull();
    expect(inUse("e", locks([{ agent_id: "a", mode: "shared" }]), name)).toEqual({ tone: "run", text: "Claude Code uses it" });
    expect(inUse("e", locks([{ agent_id: "a", mode: "shared" }, { agent_id: "a", mode: "shared" }]), name)?.text).toBe("Claude Code uses it");
    expect(inUse("e", locks([{ agent_id: "a" }, { agent_id: "b" }], [{ agent_id: "a", mode: "exclusive" }]), name)?.text).toBe("2 agents use it, 1 waiting");
    expect(inUse("e", locks([{ agent_id: "b", mode: "exclusive" }], [{}, {}]), name)?.text).toBe("Codex alone, 2 waiting");
    expect(inUse("e", locks([], [{}]), name)).toEqual({ tone: "idle", text: "1 waiting" });
    expect(envUse("e", locks([{ mode: "shared" }], [{ mode: "exclusive" }])).alone).toBe(false);
  });
  it("the settings say since when, and whether it is alone", () => {
    const since = Date.parse(at) / 1000;
    expect(holdText({ since, mode: "exclusive" }, false)).toMatch(/^since .+, alone: all others wait for it to end$/);
    expect(holdText({ since, mode: "shared" }, true)).toMatch(/^waiting since /);
    expect(holdText({}, false)).toBe("");
  });
  it("on the card it takes the place of 'Reachable', never that of a problem", () => {
    const used = locks([{ agent_id: "a", mode: "shared" }]);
    const lines = (status: Entity["status"], l = used) => envCard(env({ status }), l, name).lines.map((x) => x.text);
    expect(lines({ state: "IDLE", last_probed_at: at })).toEqual(["Claude Code uses it"]);
    expect(lines({ state: "FAULT", last_probed_at: at })).toEqual(["Cannot be reached", "Claude Code uses it"]);
    expect(lines({ state: "IDLE", ssh_auth_ok: false, last_probed_at: at }, {} as typeof used)).toEqual(["Answers, but login fails"]);
  });
});
