"""F51 phone layout (docs/14 §3.4): the rules in the Studio scripts that change on a phone, run in Node."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node

FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "cards.js", "inbox.js", "chat.js")]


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
  URLSearchParams, Date, Map, Set,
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

    def test_enter_sends_on_a_keyboard_and_is_a_new_line_on_a_touch_screen(self) -> None:
        run_phone('assert.equal(chatEnterSends({ key: "Enter" }), true); assert.equal(chatEnterSends({ key: "Enter", shiftKey: true }), false);')
        run_phone('assert.equal(chatEnterSends({ key: "Enter" }), false);', touch=True)

    def test_build_mode_on_a_phone_neither_saves_nor_connects_cards(self) -> None:
        run_phone("""
appState.data = { active_canvas_id: "c1", inventory: { agents: [{ id: "a1", kind: "agent", name: "A" }], projects: [{ id: "p1", kind: "project", name: "P" }], envs: [] },
  canvases: [{ id: "c1", name: "C", cards: [{ entity_id: "a1", kind: "agent", x: 0, y: 0 }, { entity_id: "p1", kind: "project", x: 300, y: 0 }], edges: [] }] };
appState.studioMode = "build";
await assert.rejects(saveNow(), /手机上只能查看画布/);
scheduleSave();
assert.equal(canvasDirty, false);
appState.connecting = { sourceId: "a1", sx: 0, sy: 0, currX: 0, currY: 0 };
finishConnection("p1");
assert.deepEqual([appState.connecting, getActiveCanvas().edges.length], [null, 0]);
assert.equal(calls.filter((c) => c.method === "PUT").length, 0);
appState.studioMode = "run";  // run mode on a phone still saves (nothing there edits the canvas by hand)
scheduleSave();
assert.equal(canvasDirty, true);
""")


if __name__ == "__main__":
    unittest.main()
