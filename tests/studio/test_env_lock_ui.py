"""F70 in Studio: the Env card shows who uses the Env, and a waiting task says what it waits for."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node

FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "canvas.js", "live.js", "cards.js", "task-status.js")]


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class EnvLockUiTests(unittest.TestCase):
    def test_card_and_task_line_show_the_brokers_lock_state(self) -> None:
        out = _run_node(r"""
const fs = require("fs"), vm = require("vm");
const nodes = { innerHTML: "", style: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => true }, querySelectorAll: () => [] };
const ctx = {
  window: { matchMedia: () => ({ matches: false }) }, navigator: { language: "zh-CN" }, localStorage: { getItem: () => null, setItem() {} },
  document: { getElementById: () => nodes, querySelectorAll: () => [], querySelector: () => null, addEventListener() {} },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, URLSearchParams,
};
vm.createContext(ctx);
for (const file of FILES) vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
process.stdout.write(vm.runInContext(`
bindCardEvents = renderEdges = renderAll = () => {};
const since = new Date(2026, 11, 18, 9, 5).getTime() / 1000;
appState.data = {
  active_canvas_id: "c", inventory: { agents: [], projects: [], envs: [{ id: "env-1", kind: "env", name: "Bench", env_type: "ssh" }] },
  canvases: [{ id: "c", name: "C", edges: [], cards: [{ kind: "env", entity_id: "env-1", x: 0, y: 0 }] }],
};
appState.live.connected = true;
const card = () => { renderCanvas(); return (document.getElementById("x").innerHTML.match(/data-env-lock title="([^"]*)"/) || [])[1] || null; };
const out = { idle: card() };
appState.live.envLocks = { "env-1": {
  holders: [{ task_id: "bench-1", mode: "exclusive", state: "HELD", since }], waiting: [{ task_id: "build-2", mode: "shared", state: "WAITING", since }],
} };
out.zh = card();
setLang("en"); out.en = card(); setLang("zh");
out.task = taskStatusLine(
  { status: "RUNNING", stage: "EXECUTING_AGENT", progress: { env_wait: { env_id: "env-1", mode: "exclusive", since } } },
  { now: new Date((since + 240) * 1000) },
).text;
appState.live.connected = false;
out.offline = card();
JSON.stringify(out);
`, ctx));
""".replace("FILES", json.dumps(FILES)))
        self.assertEqual(out, {
            "idle": None,
            "zh": "bench-1 使用中（独占，09:05 起）、1 条命令在等",
            "en": "In use by bench-1 (exclusive, since 09:05), 1 waiting",
            "task": "在等环境「Bench」空出来（独占） · 已 4 分钟",
            "offline": None,
        })
