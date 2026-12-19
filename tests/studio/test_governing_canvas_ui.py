"""F61 part 2 in Studio: the canvas selector, the governing-canvas notices and the switch, run in Node."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node

FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "canvas.js", "canvas-setup.js", "run-mode.js", "chat.js", "dispatch-modal.js")]

# Two canvases hold project "demo" (the copy does not govern it); the copy also holds "other", which it governs.
STATE = r"""
const project = (id, name) => ({ id: "dir-" + id, kind: "project", name, project_id: id });
const canvas = (id, name, projects) => ({ id, name, cards: projects.map((p) => ({ kind: "project", entity_id: "dir-" + p })), edges: [] });
appState.data = {
  active_canvas_id: "copy", inventory: { agents: [], projects: [project("demo", "Demo"), project("other", "")], envs: [] },
  canvases: [canvas("main", "Main", ["demo"]), canvas("copy", "Copy", ["demo", "other"]), canvas("blank", "Blank", [])],
  _computed: { revision: 4, project_canvases: {
    demo: { canvas_ids: ["main", "copy"], governing_canvas_id: "main" },
    other: { canvas_ids: ["copy"], governing_canvas_id: "copy" },
  } },
};
appState.live.connected = true;
"""


def run_studio(body: str) -> None:
    """Run `body` (async, may `assert`) with the scripts loaded, the state above and a recording `fetch`."""
    _run_node(r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
function classList() {
  const set = new Set();
  return { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c), toggle: (c, on) => (on ? set.add(c) : set.delete(c)) };
}
const elements = {};
const el = (id) => (elements[id] ||= {
  id, classList: classList(), dataset: {}, children: [], setAttribute() {}, addEventListener() {}, appendChild() {}, remove() {},
  replaceChildren(...items) { this.children = items; }, querySelector: () => null, querySelectorAll: () => [],
});
const calls = [], toasts = [], replies = [];
const ctx = {
  assert, calls, toasts, replies, el,
  Option: function (text, value, _d, selected) { return { text, value, selected: Boolean(selected) }; },
  window: { matchMedia: () => ({ matches: false }) },
  document: { getElementById: el, addEventListener() {}, querySelectorAll: () => [], createElement: () => el("x" + Math.random()), visibilityState: "visible" },
  localStorage: { getItem: () => null, setItem() {} }, navigator: { language: "zh-CN" },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  URLSearchParams,
  collectInfraHostIds: () => [], renderTailscaleBanner() {}, refreshLiveSnapshot: async () => null,
  // `replies` are answered first, in order; anything else gets an empty 200.
  fetch: async (url, options = {}) => {
    calls.push({ url, method: options.method || "GET", body: options.body ? JSON.parse(options.body) : null });
    const reply = replies.shift() || { status: 200, body: {} };
    return { ok: reply.status < 400, status: reply.status, json: async () => reply.body };
  },
};
vm.createContext(ctx);
for (const file of FILES) vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
// `plain` copies a value into the scripts' realm, where the expected literals of a test body are made.
vm.runInContext("renderAll = renderCanvasSettingsModal = () => {}; showToast = (message, kind) => toasts.push([message, kind]); plain = (value) => JSON.parse(JSON.stringify(value));", ctx);
vm.runInContext("(async () => {" + STATE + BODY + "\n})()", ctx).then(() => process.stdout.write("{}")).catch((err) => { console.error(err); process.exit(1); });
""".replace("FILES", json.dumps(FILES)).replace("STATE", json.dumps(STATE)).replace("BODY", json.dumps(body)))


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class GoverningCanvasUiTests(unittest.TestCase):
    def test_the_top_bar_lists_canvases_with_their_projects_and_asks_for_a_project_only_when_there_are_several(self) -> None:
        run_studio("""
renderTopbar();
assert.deepEqual(plain(el("topbar-canvas").children), [
  { text: "Main · Demo", value: "main", selected: false },
  { text: "Copy · Demo、other", value: "copy", selected: true },
  { text: "Blank · 没有项目", value: "blank", selected: false },
]);
assert.ok(!el("topbar-project-field").classList.contains("hidden"));
assert.deepEqual(plain(el("live-run-project").children.map((o) => o.value)), ["demo", "other"]);
appState.live.projectByCanvas.set("copy", "other");
assert.equal(getRunModeProjectId(), "other");
appState.data.active_canvas_id = "main";
renderTopbar();
assert.ok(el("topbar-project-field").classList.contains("hidden"));
assert.equal(getRunModeProjectId(), "demo");
""")

    def test_a_canvas_says_which_canvas_governs_its_project_from_the_state_the_server_computed(self) -> None:
        run_studio("""
assert.equal(governingLineText(projectGoverningOn("other", "copy")), "由这张画布管");
assert.equal(governingLineText(projectGoverningOn("demo", "copy")), "由画布「Main」管");
assert.equal(projectGoverningOn("demo", "blank"), null);  // not on that canvas for the server: nothing is claimed
renderGoverningBanner();
const banner = el("governing-banner");
assert.ok(!banner.classList.contains("hidden"));
assert.ok(banner.innerHTML.includes("项目 demo 现在由画布「Main」管") && !banner.innerHTML.includes("other"));
assert.ok(banner.innerHTML.includes('data-governing-switch="demo" data-canvas-id="copy"'));
renderTopbar();
assert.equal(el("btn-new-run").disabled, true);  // the Broker refuses a run from a canvas that does not govern
openDispatchModal();  // the other ways into the dispatch window say why instead of opening it
assert.deepEqual([_dispatchState.open, toasts[0][0].includes("先点「改用这张画布」"), toasts[0][1]], [false, true, "warn"]);

// The governing canvas was deleted and two canvases still hold the project: withdrawn, offered on each of them.
appState.data._computed.project_canvases.demo.governing_canvas_id = null;
assert.equal(governingLineText(projectGoverningOn("demo", "main")), "没有生效画布，权限已撤销");
assert.equal(canvasUngovernedProjects(appState.data.canvases[0]).length, 1);
renderGoverningBanner();
assert.ok(banner.innerHTML.includes("权限已全部撤销"));

appState.data.active_canvas_id = "blank";
renderGoverningBanner();
assert.ok(banner.classList.contains("hidden"));
""")

    def test_a_conversation_off_the_governing_canvas_is_read_only_with_the_reason_and_the_list_follows_the_canvas(self) -> None:
        run_studio("""
appState.live.brains = [{ brain_id: "b1", name: "B", project_ids: ["demo"] }];
appState.live.projectRegistered = true;
appState.live.projectId = "demo";
appState.studioMode = "run";
renderChatCenter();
await syncChatData({ force: true });
assert.ok(calls.some((c) => c.url === "/api/live/conversations?project_id=demo&canvas_id=copy"));

const base = { conversation_id: "c1", project_id: "demo", brain_id: "b1", canvas_id: "copy", governing_canvas_id: "main" };
assert.equal(chatGoverningBlock({ ...base, read_only: false }, false), null);
assert.equal(chatGoverningBlock({ ...base, read_only: true, legacy: true }, false), null);  // an earlier run keeps its own reason
const block = chatGoverningBlock({ ...base, read_only: true }, false);
assert.deepEqual([block.projectId, block.canvasId], ["demo", "copy"]);
assert.equal(chatComposerBlock({ ...base, read_only: true }), block.text);
assert.ok(block.text.includes("画布「Copy」上开的") && block.text.includes("由画布「Main」管"));
assert.ok(chatGoverningBlock({ ...base, read_only: true, governing_canvas_id: null }, false).text.includes("没有生效画布"));
const proposal = { message_id: "m1", proposal: { goal: "g" } };
assert.equal(chatProposalStartable(proposal, { conversation: { ...base, read_only: false }, cards: [] }), true);
assert.equal(chatProposalStartable(proposal, { conversation: { ...base, read_only: true }, cards: [] }), false);

// A run started on another canvas of the project (focused from the inbox) is shown on that canvas.
appState.live.mappedRuns = [{ id: "r-main", canvas_id: "main" }, { id: "r-here", canvas_id: "copy" }, { id: "r-gone", canvas_id: "deleted" }];
assert.deepEqual(["r-main", "r-here", "r-gone"].map(chatOtherCanvasOfRun), ["main", null, null]);

// A new conversation: refused up front on a canvas that does not govern, created on the selected canvas otherwise.
chatState.selectedId = CHAT_NEW;
assert.ok(chatComposerBlock(null).includes("新对话要在管这个项目的画布上开"));
assert.equal(chatCanStartHere(null), false);
appState.data._computed.project_canvases.demo.governing_canvas_id = "copy";
assert.equal(chatComposerBlock(null), "");
await createChatConversation();
assert.deepEqual(plain(calls.find((c) => c.method === "POST").body), { project_id: "demo", brain_id: "b1", autonomy: "semi", canvas_id: "copy" });
""")

    def test_a_refused_switch_is_explained_from_its_code_in_both_languages(self) -> None:
        run_studio("""
appState.live.mappedRuns = [{ id: "run-1", title: "Fix login" }];
appState.live.brains = [{ brain_id: "b1", name: "Planner" }];
const refusal = (detail) => governingSwitchErrorText({ message: detail.message, detail }, "demo", "copy");
const cases = {
  unfinished_runs: [{ runs: ["run-1", "run-2"] }, "未结束的批次（Fix login (run-1)、run-2）", "unfinished runs (Fix login (run-1), run-2)"],
  brain_turn_running: [{ brains: ["b1"] }, "Brain（Planner）正在处理", "a Brain turn is in progress for project demo (Planner)"],
  project_not_on_canvas: [{}, "画布「Copy」上已经没有项目 demo 的卡片", "“Copy” no longer holds a card of project demo"],
  canvas_does_not_compile: [{}, "画布「Copy」现在编译不出权限", "“Copy” cannot be compiled into permissions"],
};
for (const [code, [extra, zh, en]] of Object.entries(cases)) {
  const detail = { code, message: "SERVER ENGLISH", ...extra };
  setLang("zh");
  assert.ok(refusal(detail).includes(zh) && !refusal(detail).includes("SERVER ENGLISH"), code);
  setLang("en");
  assert.ok(refusal(detail).includes(en) && !refusal(detail).includes("SERVER ENGLISH"), code);
}
setLang("zh");
assert.equal(governingSwitchErrorText({ message: "boom" }, "demo", "copy"), "切换失败：boom");

// The same refusal on a save (PUT 422): the message every save caller shows is the translated one.
replies.push({ status: 422, body: { detail: { code: "unfinished_runs", projects: { demo: ["run-1"] }, message: "SERVER ENGLISH" } } });
await assert.rejects(saveNow(), /^Error: demo \\(run-1\\) 还有未结束的批次/);
""")

    def test_a_switch_adopts_the_returned_state_so_the_next_save_does_not_conflict_and_reports_the_brain_files(self) -> None:
        run_studio("""
const switched = JSON.parse(JSON.stringify(appState.data));
switched.active_canvas_id = "main";  // what the server has stored; the operator is looking at "copy"
switched._computed = { revision: 9, project_canvases: { ...switched._computed.project_canvases, demo: { canvas_ids: ["main", "copy"], governing_canvas_id: "copy" } } };
replies.push({ status: 200, body: {
  changed: true, project_id: "demo", canvas_id: "copy", from_canvas_id: "main", state: switched,
  brain_files: [{ agent_id: "a1", agent_name: "Planner", outcome: "SENT" }, { agent_id: "a2", agent_name: "Lead", outcome: "NEEDS_UPDATE" },
                { agent_id: "a3", agent_name: "Far", outcome: "NOT_SENT", reason: "SERVER REASON" }],
} });
assert.equal(await switchGoverningCanvas("demo", "copy"), true);
assert.deepEqual(plain(calls[0]), { url: "/api/projects/demo/governing-canvas", method: "POST", body: { canvas_id: "copy" } });
assert.equal(projectGoverningOn("demo", "copy").status, "governing");
assert.equal(appState.data.active_canvas_id, "copy");
const [text, kind] = toasts[0];
assert.equal(kind, "warn");
for (const part of ["项目 demo 现在由画布「Copy」管", "已发给 Planner 所在的节点", "Far 的说明文件没能发出", "Lead 的说明文件需要更新"]) assert.ok(text.includes(part), part);
assert.ok(!text.includes("SERVER REASON"));
replies.push({ status: 200, body: { _computed: { ...appState.data._computed, revision: 10 } } });
await saveNow();
assert.equal(calls[calls.length - 1].body.base_revision, 9);

// Refused: nothing changes here and the reason is shown.
replies.push({ status: 409, body: { detail: { code: "brain_turn_running", brains: ["b9"], message: "SERVER ENGLISH" } } });
assert.equal(await switchGoverningCanvas("demo", "main"), false);
assert.equal(projectGoverningOn("demo", "copy").status, "governing");
assert.deepEqual([toasts[1][1], toasts[1][0].includes("Brain（b9）正在处理")], ["error", true]);
""")


if __name__ == "__main__":
    unittest.main()
