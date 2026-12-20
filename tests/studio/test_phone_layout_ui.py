"""F51 phone layout (docs/14 §3.4): the rules in the Studio scripts that change on a phone, run in Node."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node

FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "cards.js", "inbox.js", "chat.js", "task-drawer.js", "phone.js", "interactions.js")]


def run_phone(body: str, *, phone: bool = True, touch: bool = False) -> None:
    """Run `body` (async, may `assert`) with the scripts loaded and a phone-sized (or wide) window."""
    _run_node(r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
function classList() {
  const set = new Set();
  return { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c), toggle: (c, on) => (on ? set.add(c) : set.delete(c)) };
}
const elements = {};
const el = (id) => (elements[id] ||= { id, classList: classList(), dataset: {}, setAttribute() {}, scrollIntoView() {} });
const calls = [];
const ctx = {
  assert, calls, el,
  window: { matchMedia: (q) => ({ matches: q.includes("max-width") ? PHONE : q.includes("coarse") ? TOUCH : false }) },
  document: { getElementById: el, addEventListener() {}, querySelectorAll: () => [], createElement: () => el("x" + Math.random()) },
  localStorage: { getItem: () => null, setItem() {} }, navigator: { language: "zh-CN" },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  URLSearchParams, Date, Map, Set, queueMicrotask,
  fetch: async (url, options = {}) => { calls.push({ url, method: options.method || "GET" }); return { ok: true, status: 200, json: async () => ({}) }; },
};
vm.createContext(ctx);
for (const file of FILES) vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
vm.runInContext("(async () => {" + BODY + "\n})()", ctx).then(() => process.stdout.write("{}")).catch((err) => { console.error(err); process.exit(1); });
""".replace("FILES", json.dumps(FILES)).replace("PHONE", json.dumps(phone)).replace("TOUCH", json.dumps(touch))
       .replace("BODY", json.dumps(body)))


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class PhoneLayoutTests(unittest.TestCase):
    def test_a_phone_opens_on_the_conversation_list_and_a_wide_screen_on_the_newest(self) -> None:
        run_phone('assert.equal(chatAutoSelection([{ conversation_id: "c1" }]), null);')
        run_phone('assert.equal(chatAutoSelection([{ conversation_id: "c1" }]), "c1");', phone=False)

    def test_the_inbox_takes_a_phone_screen_until_its_back_button_or_an_opened_conversation(self) -> None:
        run_phone("""
appState.studioMode = "run";
navigateToInbox();
assert.ok(el("run-workspace").classList.contains("inbox-open"));
closeInboxView();
assert.ok(!el("run-workspace").classList.contains("inbox-open"));
navigateToInbox();
selectChatConversation("c1");
assert.ok(!el("run-workspace").classList.contains("inbox-open"));
""")

    def test_back_closes_one_screen_at_a_time_and_a_closed_screen_takes_its_entry_along(self) -> None:
        run_phone("""
const entries = [null];
let at = 0;
globalThis.history = {
  get state() { return entries[at]; },
  pushState(state) { entries.length = at + 1; entries.push(state); at += 1; },
  go(n) { at += n; onPhoneBack({ state: entries[at] }); },
};
const settle = () => Promise.resolve();
document.querySelectorAll = () => [];
appState.studioMode = "run";
chatState.selectedId = "c1"; syncPhoneHistory(); await settle();
taskDrawerState.open = true; syncPhoneHistory(); await settle();
assert.equal(at, 2);
history.go(-1); await settle();
assert.deepEqual([taskDrawerState.open, chatState.selectedId, at], [false, "c1", 1]);
history.go(-1); await settle();
assert.deepEqual([chatState.selectedId, at], [null, 0]);

// Closed by its own button: the entry goes too, so the next Back does not stop at a screen that is gone.
chatState.selectedId = "c1"; syncPhoneHistory(); await settle();
closeChatConversation(); await settle();
assert.equal(at, 0);

// A window above the conversation is what Back closes; the conversation stays.
chatState.selectedId = "c1"; syncPhoneHistory(); await settle();
let closed = 0;
document.querySelectorAll = () => [{ querySelector: () => ({ click: () => { closed += 1; } }) }];
history.go(-1); await settle();
assert.deepEqual([closed, chatState.selectedId, at], [1, "c1", 1]);
""")

    def test_a_cards_settings_are_a_screen_that_back_or_a_swipe_closes(self) -> None:
        run_phone("""
appState.studioMode = "build";
const panel = { classList: el("panel").classList, contains: () => false };
document.querySelector = () => panel;
renderInspector = renderCanvas = () => {};
openPhoneInspector("a1");
assert.equal(appState.selection.id, "a1");
assert.equal(phoneLayers().length, 1);
phoneLayers()[0]();
assert.deepEqual([phoneInspectorOpen, phoneLayers().length], [false, 0]);
assert.deepEqual([swipeCloses(150, 900, 390), swipeCloses(60, 80, 390), swipeCloses(60, 900, 390), swipeCloses(-200, 100, 390)], [true, true, false, false]);
""")

    def test_two_fingers_zoom_the_canvas_around_themselves_and_one_moves_it(self) -> None:
        run_phone("""
const view = { zoom: 0.5, pan: { x: 20, y: 10 } };
const moved = touchCanvasView(view, [{ x: 5, y: 5 }], [{ x: 15, y: 25 }]);
assert.equal(JSON.stringify(moved), JSON.stringify({ zoom: 0.5, pan: { x: 30, y: 30 } }));
const zoomed = touchCanvasView(view, [{ x: 100, y: 100 }, { x: 200, y: 100 }], [{ x: 50, y: 100 }, { x: 250, y: 100 }]);
assert.equal(zoomed.zoom, 1);
const under = (v) => [(150 - v.pan.x) / v.zoom, (100 - v.pan.y) / v.zoom];
assert.equal(JSON.stringify(under(zoomed)), JSON.stringify(under(view)));
""")

    def test_an_open_keyboard_gives_the_css_the_part_still_visible(self) -> None:
        run_phone("""
const css = {};
document.documentElement = { clientHeight: 800, classList: el("root").classList, style: { setProperty: (name, value) => { css[name] = value; } } };
window.visualViewport = { scale: 1, height: 460, offsetTop: 250 };
fitPhoneKeyboard();
assert.deepEqual([css["--visible-height"], css["--visible-top"], el("root").classList.contains("keyboard-open")], ["460px", "250px", true]);
""")

    def test_the_conversation_header_keeps_one_line_on_a_phone(self) -> None:
        body = """
const conv = { conversation_id: "c1", title: "T", state: "active", active_run_id: "r1", run_ids: ["r1"] };
chatState.selectedId = "c1";
renderChatHead(conv, null);
const html = el("chat-head").innerHTML;
assert.ok(/<button[^>]*data-chat-back[^>]*aria-label="返回对话列表"/.test(html));
assert.equal(html.includes('<details class="more-menu">'), %s);
assert.ok(html.includes("停止批次"));
el("chat-head").innerHTML = "menu open";
renderChatHead(conv, null);
assert.equal(el("chat-head").innerHTML, "menu open");  // a refresh that changes nothing leaves the menu alone
"""
        run_phone(body % "true")
        run_phone(body % "false", phone=False)

    def test_enter_sends_on_a_keyboard_and_is_a_new_line_on_a_touch_screen(self) -> None:
        run_phone('assert.equal(chatEnterSends({ key: "Enter" }), true); assert.equal(chatEnterSends({ key: "Enter", shiftKey: true }), false);')
        run_phone('assert.equal(chatEnterSends({ key: "Enter" }), false);', touch=True)

    def test_build_mode_on_a_phone_saves_settings_and_never_connects_cards(self) -> None:
        run_phone("""
appState.data = { active_canvas_id: "c1", inventory: { agents: [{ id: "a1", kind: "agent", name: "A" }], projects: [{ id: "p1", kind: "project", name: "P" }], envs: [] },
  canvases: [{ id: "c1", name: "C", cards: [{ entity_id: "a1", kind: "agent", x: 0, y: 0 }, { entity_id: "p1", kind: "project", x: 300, y: 0 }], edges: [] }] };
appState.studioMode = "build";
appState.connecting = { sourceId: "a1", sx: 0, sy: 0, currX: 0, currY: 0 };
finishConnection("p1");
assert.deepEqual([appState.connecting, getActiveCanvas().edges.length], [null, 0]);
scheduleSave();
assert.equal(canvasDirty, true);
""")


if __name__ == "__main__":
    unittest.main()
