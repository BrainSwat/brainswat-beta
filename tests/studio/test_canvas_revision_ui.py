"""Studio canvas revision behavior through the real save and live poll handlers."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node


def run_canvas_script(body: str) -> None:
    files = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "live.js")]
    _run_node(r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
function element() {
  return {
    dataset: {}, children: [], listeners: {}, setAttribute() {},
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.append(node); node.parent = this; },
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
    addEventListener(event, fn) { this.listeners[event] = fn; },
  };
}
const toasts = element(), calls = [], renders = [], timers = new Map();
let nextTimer = 0, poll, server = state(2, "Remote canvas"), handleRequest;
function state(revision, name) {
  return {
    _computed: { revision }, active_canvas_id: "c1", inventory: { agents: [], projects: [], envs: [] },
    canvases: [{ id: "c1", name, cards: [], edges: [] }],
  };
}
const reply = (status, payload) => ({ status, ok: status < 400, json: async () => JSON.parse(JSON.stringify(payload)) });
const ctx = {
  assert, calls, renders, timers, toasts, state, reply,
  setRequestHandler: (fn) => { handleRequest = fn; },
  setServer: (revision, name) => { server = state(revision, name); },
  pollOnce: () => poll(),
  document: { createElement: element, getElementById: (id) => id === "toast-container" ? toasts : null },
  setTimeout: (fn) => { timers.set(++nextTimer, fn); return nextTimer; },
  clearTimeout: (id) => timers.delete(id),
  setInterval: (fn, delay) => { assert.equal(delay, 6000); poll = fn; return 1; },
  clearInterval: () => {},
  EventSource: class { addEventListener() {} close() {} },
  URLSearchParams,
  fetch: async (url, options) => {
    const method = options.method || "GET";
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({ url, method, body });
    const custom = handleRequest?.(url, method, body);
    if (custom) return custom;
    if (url.startsWith("/api/live/snapshot?")) {
      return reply(200, { connected: true, project_id: "c1", canvas_revision: server._computed.revision });
    }
    if (url === "/api/live/brains") return reply(200, { brains: [] });
    if (url === "/api/state" && method === "GET") return reply(200, server);
    if (url === "/api/state" && method === "PUT") {
      const revision = server._computed.revision;
      if (revision !== body.base_revision) return reply(409, { detail: "Canvas was modified", revision });
      server = state(revision + 1, body.canvases[0].name);
      return reply(200, server);
    }
    throw new Error(`Unexpected request ${method} ${url}`);
  },
};
vm.createContext(ctx);
for (const path of FILES) vm.runInContext(fs.readFileSync(path, "utf8"), ctx);
vm.runInContext(`
  appState.data = state(1, "Local canvas");
  appState.live.connected = true;
  appState.live.projectId = "c1";
  refreshLiveBrainStatus = async () => {};
  refreshNodeHubData = async () => {};
  refreshProjectMergeChecks = async () => {};
  renderAll = (options) => renders.push(options);
  connectLiveSse();
`, ctx);
vm.runInContext(`globalThis.run = async () => { BODY };`, ctx);
ctx.run().then(() => process.stdout.write('{"ok":true}')).catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
""".replace("FILES", json.dumps(files)).replace("BODY", body))


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class CanvasRevisionUiTests(unittest.TestCase):
    def test_conflict_is_sticky_and_reload_discards_local_changes(self) -> None:
        for lang, message, button in (
            ("zh", "画布已在别处修改，你的这次改动没有保存", "重新加载"),
            ("en", "The canvas was modified elsewhere. Your changes were not saved.", "Reload"),
        ):
            with self.subTest(lang=lang):
                run_canvas_script(f"""
setLang({json.dumps(lang)}, {{ persist: false, render: false }});
appState.data.canvases[0].name = "Unsaved edit";
scheduleSave();
const tick = timers.get(saveTimer);
timers.delete(saveTimer);
await tick();
assert.equal(calls[0].body.base_revision, 1);
assert.equal(appState.data._computed.revision, 1);
assert.equal(appState.data.canvases[0].name, "Unsaved edit");
assert.equal(timers.size, 0);
assert.equal(toasts.children.length, 1);
const [banner] = toasts.children;
const [message, , reload] = banner.children;
assert.equal(message.textContent, {json.dumps(message, ensure_ascii=False)});
assert.equal(reload.textContent, {json.dumps(button, ensure_ascii=False)});

scheduleSave();
await assert.rejects(saveNow(), {{ status: 409 }});
await pollOnce();
assert.equal(calls.filter((call) => call.url === "/api/state").length, 1);
assert.equal(toasts.children[0], banner);

setRequestHandler((url, method) => url === "/api/state" && method === "GET" && reply(500, {{ detail: "Unavailable" }}));
await reload.listeners.click();
assert.equal(reload.disabled, false);
assert.equal(toasts.children[0], banner);
assert.equal(appState.data.canvases[0].name, "Unsaved edit");
setRequestHandler(null);
await reload.listeners.click();
assert.ok(!toasts.children.includes(banner));
assert.equal(appState.data.canvases[0].name, "Remote canvas");
assert.equal(appState.data._computed.revision, 2);
assert.equal(renders.at(-1).forceInspector, true);

await saveNow(state(99, "Imported canvas"));
assert.equal(calls.at(-1).body.base_revision, 2);
assert.equal(appState.data.canvases[0].name, "Imported canvas");
assert.equal(appState.data._computed.revision, 3);
const beforeInvalid = calls.length;
await assert.rejects(saveNow(null), {{ name: "TypeError" }});
assert.equal(calls.length, beforeInvalid);
""")

    def test_poll_refreshes_idle_canvas_and_leaves_pending_edits_alone(self) -> None:
        run_canvas_script(r"""
appState.selection = { type: "card", id: "a1" };
appState.pan = { x: 80, y: 90 };
appState.zoom = 1.2;
await pollOnce();
await pollOnce();
const gets = () => calls.filter((call) => call.url === "/api/state" && call.method === "GET").length;
assert.equal(gets(), 1);
assert.equal(appState.data._computed.revision, 2);
assert.equal(appState.data.canvases[0].name, "Remote canvas");
assert.equal(appState.selection.id, "a1");
assert.equal(appState.pan.x, 80);
assert.equal(appState.zoom, 1.2);
assert.ok(renders.some((options) => options.forceInspector));
assert.equal(toasts.children.length, 0);

appState.data.canvases[0].name = "Pending local edit";
scheduleSave();
setServer(3, "Another window");
await pollOnce();
assert.equal(gets(), 1);
assert.equal(appState.data.canvases[0].name, "Pending local edit");
assert.equal(appState.data._computed.revision, 2);
assert.notEqual(saveTimer, null);
""")

    def test_in_flight_refresh_cannot_overwrite_an_edit_and_saves_are_serialized(self) -> None:
        run_canvas_script(r"""
let finishGet, startGet;
const getStarted = new Promise((resolve) => { startGet = resolve; });
setRequestHandler((url, method) => {
  if (url !== "/api/state" || method !== "GET") return;
  startGet();
  return new Promise((resolve) => { finishGet = resolve; });
});
const poll = pollOnce();
await getStarted;
appState.data.canvases[0].name = "Edited during GET";
scheduleSave();
finishGet(reply(200, state(2, "Remote canvas")));
await poll;
assert.equal(appState.data.canvases[0].name, "Edited during GET");
assert.equal(appState.data._computed.revision, 1);

let finishPut, startPut;
const putStarted = new Promise((resolve) => { startPut = resolve; });
setRequestHandler((url, method, body) => {
  if (url !== "/api/state" || method !== "PUT" || body.base_revision !== 1) return;
  startPut();
  return new Promise((resolve) => { finishPut = resolve; });
});
const first = saveNow();
await putStarted;
await pollOnce();
assert.equal(calls.filter((call) => call.url === "/api/state" && call.method === "GET").length, 1);
appState.data.canvases[0].name = "Second local edit";
const second = saveNow();
assert.equal(calls.filter((call) => call.method === "PUT").length, 1);
setServer(2, "Edited during GET");
finishPut(reply(200, state(2, "Edited during GET")));
await Promise.all([first, second]);
assert.deepEqual(Array.from(calls.filter((call) => call.method === "PUT"), (call) => call.body.base_revision), [1, 2]);
assert.equal(appState.data._computed.revision, 3);
assert.equal(appState.data.canvases[0].name, "Second local edit");
""")

    def test_env_probe_advances_revision_only_when_no_other_write_intervened(self) -> None:
        run_canvas_script(r"""
const envProbeUrl = "/api/envs/e1/probe";
setRequestHandler((url, method) => {
  if (url === envProbeUrl && method === "POST") return reply(200, { probe: {}, state: state(2, "Local canvas") });
});
await apiFetch(envProbeUrl, { method: "POST" });
assert.equal(appState.data._computed.revision, 2);
setRequestHandler((url, method) => {
  if (url === envProbeUrl && method === "POST") return reply(200, { probe: {}, state: state(4, "Remote canvas") });
});
await apiFetch(envProbeUrl, { method: "POST" });
assert.equal(appState.data._computed.revision, 2);
assert.equal(appState.data.canvases[0].name, "Local canvas");
""")
