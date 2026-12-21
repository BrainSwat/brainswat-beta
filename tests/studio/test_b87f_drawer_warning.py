"""B87 ⑥: the task drawer shows the Broker's skipped-test warning, and nothing when there is none."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / n) for n in (
    "i18n.js", "core.js", "live.js", "task-status.js", "live-task.js", "inspector-diff.js", "task-drawer.js", "dag.js",
    "run-mode.js",
)]
WARNING = "unit-tests: skipped 4 -> 84 (last accepted: t-base); a tool may be missing on <desk>"
OUTSIDE = ["tools/debug_<1>.py", "notes/scratch.md"]  # B162: files outside the task's scope


def _render(lang: str) -> dict:
    script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set();
  return {{
    id, _html: "", value: "", dataset: {{}},
    classList: {{ toggle() {{}}, add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }} }},
    setAttribute() {{}}, getAttribute() {{ return null; }}, addEventListener() {{}}, focus() {{}},
    contains() {{ return false; }}, closest() {{ return null; }},
    get innerHTML() {{ return this._html; }}, set innerHTML(v) {{ this._html = String(v); }},
    querySelector() {{ return null; }}, querySelectorAll() {{ return []; }},
  }};
}}
const els = {{}};
const ctx = {{
  document: {{
    activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)),
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}},
    createElement: () => ({{ innerHTML: "", content: {{ firstElementChild: null }} }}),
  }},
  fetch: async () => ({{ ok: true, status: 200, json: async () => ({{}}), text: async () => "{{}}" }}),
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshLiveSnapshot: async () => {{}}, renderAll: () => {{ ctx.renderTaskDrawer({{ force: true }}); }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const out = vm.runInContext(`
  setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});
  appState.data = {{
    active_canvas_id: "c1",
    canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "desk", kind: "agent" }}], edges: [] }}],
    inventory: {{ agents: [{{ id: "desk", kind: "agent", name: "Desk" }}], projects: [], envs: [] }},
  }};
  appState.live.connected = true; appState.live.projectId = "p1";
  appState.live.mappedRuns = normalizeBrokerRuns({{ project_id: "p1", runs: [{{
    run_id: "r1", title: "Run", goal: "Goal", status: "ACTIVE",
    tasks: ["t-jump", "t-calm"].map((id) => ({{ task_id: id, title: id, task_type: "IMPLEMENT", status: "IN_REVIEW",
      target_agent: "desk", attempt_no: 1, max_retries: 3 }})),
  }}] }});
  globalThis.getCanvasRuns = () => appState.live.mappedRuns;
  globalThis.findRunAndTask = (runId, taskId) => {{
    const run = appState.live.mappedRuns.find((r) => r.id === runId);
    return {{ run, task: run?.tasks?.find((t) => t.id === taskId) || null }};
  }};
  const open = (taskId, extra) => {{
    appState.live.selectedTaskDetail = {{ taskId, fp: "fp-" + taskId, data: {{
      task: {{ task_id: taskId, project_id: "p1", status: "IN_REVIEW", target_agent: "desk", spec: {{ verification: {{ commands: [] }} }} }},
      attempts: [{{ attempt_no: 1, status: "SUCCESS", report: {{ summary: "done", verification_results: [] }}, ...extra }}],
      events: [], logs: [], artifacts: [],
    }} }};
    openTaskDrawer("r1", taskId);
    return document.getElementById("task-drawer-content").innerHTML;
  }};
  ({{ jump: open("t-jump", {{ verification_warnings: [{json.dumps(WARNING)}] }}), calm: open("t-calm", {{}}),
     outside: open("t-jump", {{ scope_outside: {json.dumps(OUTSIDE)} }}) }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class DrawerSkipWarningTests(unittest.TestCase):
    def test_warning_shows_with_its_hint_in_both_languages_and_is_absent_otherwise(self) -> None:
        escaped = WARNING.replace("<", "&lt;").replace(">", "&gt;")
        for lang, title, hint in (("zh", "验收提醒", "不影响验收"), ("en", "Verification warnings", "does not block acceptance")):
            html = _render(lang)
            self.assertIn("data-verify-warnings", html["jump"], lang)
            self.assertIn(title, html["jump"])
            self.assertIn(hint, html["jump"])
            self.assertIn(escaped, html["jump"])
            self.assertNotIn("data-verify-warnings", html["calm"], lang)
            if lang == "en":
                section = html["jump"].split("data-verify-warnings", 1)[1].split("</div></div>", 1)[0]
                self.assertIsNone(re.search(r"[一-鿿]", section))


if __name__ == "__main__":
    unittest.main()
