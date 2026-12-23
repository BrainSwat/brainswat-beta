"""B100 ②: the run detail shows the run's closing check from Broker state and offers to finish a failed one."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_studio_modes import MOCK_EL_JS
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "run-mode.js")]
KEYS = (
    "live.finishRunPrompt", "live.runFinishedToast", "live.runFinishFailedToast", "run.closingRunning",
    "run.closingPassed", "run.closingFailed", "run.closingFailedHint", "run.closingFinished", "run.closingError",
    "run.finishBtn", "run.closingFailedTag",
)
CJK = re.compile(r"[一-鿿]")
SCHEMA = Path(__file__).resolve().parents[2] / "src" / "ma_core" / "schemas" / "event-and-webhook.schema.json"


def _render(cases: list[dict]) -> list[str]:
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null }},
  localStorage: {{ getItem: () => "zh", setItem: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, String, Promise, Error, Object,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.cases = {json.dumps(cases)};
process.stdout.write(JSON.stringify(vm.runInContext("cases.map((c) => runClosingCheckHtml(c.run, c.tasks))", ctx)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


def _run(raw_status: str, check: dict | None) -> dict:
    return {"id": "run-1", "_live": True, "raw_status": raw_status, "status": raw_status, "closing_check": check}


DONE = [{"raw_status": "ACCEPTED"}]
FAILED = {"status": "FAILED", "commit": "abcdef1234567890", "failed_checks": [{"name": "full", "exit_code": 1}]}


class RunClosingCheckUiTests(unittest.TestCase):
    def test_keys_have_zh_and_en_entries(self) -> None:
        source = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        for key in KEYS:
            match = re.search(r'"' + re.escape(key) + r'":\s*\["([^"]+)",\s*"([^"]+)"\]', source)
            self.assertIsNotNone(match, f"missing zh/en pair for {key}")
            self.assertTrue(CJK.search(match.group(1)), key)
            self.assertIsNone(CJK.search(match.group(2)), key)
        self.assertIn('"rawStatus.VERIFYING": "收尾验收中"', source)
        self.assertIn('"rawStatus.VERIFYING": "Final check"', source)

    def test_studio_listens_for_the_closing_check_events(self) -> None:
        core = (JS_DIR / "core.js").read_text(encoding="utf-8")
        events = set(json.loads(SCHEMA.read_text(encoding="utf-8"))["properties"]["event_type"]["enum"])
        for event_type in ("run.verifying", "run.verification_failed"):
            self.assertIn(event_type, events)
            self.assertIn(f'"{event_type}"', core)

    def test_banner_follows_the_brokers_check(self) -> None:
        running = {"status": "RUNNING", "node_id": "desk", "commit": "abcdef1234567890"}
        html = _render([
            {"run": _run("ACTIVE", None), "tasks": DONE},
            {"run": _run("VERIFYING", running), "tasks": DONE},
            {"run": _run("ACTIVE", running), "tasks": DONE},  # superseded: the Broker has moved on
            {"run": _run("COMPLETED", {"status": "PASSED", "commit": "abcdef1234567890"}), "tasks": DONE},
            {"run": _run("COMPLETED", {"status": "ERROR", "summary": "No online Worker"}), "tasks": DONE},
            {"run": _run("ACTIVE", FAILED), "tasks": DONE},
            {"run": _run("ACTIVE", FAILED), "tasks": [{"raw_status": "RUNNING"}]},
            {"run": _run("COMPLETED", {**FAILED, "finished_by": "operator", "reason": "flaky"}), "tasks": DONE},
        ])
        empty, verifying, superseded, passed, error, failed, fixing, finished = html
        self.assertEqual((empty, superseded), ("", ""))
        self.assertIn("desk", verifying)
        self.assertIn("abcdef1234", verifying)
        self.assertNotIn("abcdef12345", verifying)
        self.assertIn("收尾验收通过", passed)
        self.assertIn("No online Worker", error)
        self.assertIn("full", failed)
        self.assertIn('data-finish-run="run-1"', failed)
        # While fix tasks run, the run cannot be finished this way.
        self.assertNotIn("data-finish-run", fixing)
        self.assertIn("flaky", finished)
        self.assertNotIn("data-finish-run", finished)

    def test_broker_runs_reach_the_run_detail(self) -> None:
        """The real path: a Broker snapshot through normalizeBrokerRuns into the rendered run detail."""
        files = [str(JS_DIR / n) for n in (
            "i18n.js", "core.js", "live.js", "task-status.js", "task-drawer.js", "canvas.js", "dag.js", "inspector.js",
            "modes.js", "run-mode.js",
        )]
        script = f"""
const fs = require("fs"), vm = require("vm");
{MOCK_EL_JS}
const els = {{}};
const getEl = (id) => (els[id] ||= makeEl(id));
const ctx = {{
  Option: function(text, value, _d, selected) {{ return {{ text, value, selected: Boolean(selected) }}; }},
  document: {{ documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }}, getElementById: getEl,
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  taskDiffState: {{ key: null }}, resetTaskDiffState: () => {{}}, renderTaskDiffCardHtml: () => "",
  bindTaskDiffCard: () => {{}}, verificationCommandRowHtml: () => "", bindVerificationCommandList: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext(`
  setLang("zh", {{ persist: false, rerender: false }});
  appState.data = {{ active_canvas_id: "c1", canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
    inventory: {{ agents: [], projects: [], envs: [] }} }};
  appState.studioMode = "run";
  appState.live.connected = true;
  appState.live.projectId = "p1";
  appState.live.projects = [{{ project_id: "p1", name: "P1" }}];
  const task = {{ task_id: "t1", title: "Merged task", task_type: "IMPLEMENT", status: "ACCEPTED", target_agent: "a" }};
  const runs = normalizeBrokerRuns({{ project_id: "p1", runs: [
    {{ run_id: "r-verify", title: "Verifying run", goal: "g", status: "VERIFYING", tasks: [task],
       closing_check: {{ check_id: "rc-1", status: "RUNNING", node_id: "desk", commit: "abcdef1234567890" }} }},
    {{ run_id: "r-failed", title: "Failed run", goal: "g", status: "ACTIVE", tasks: [{{ ...task, task_id: "t2" }}],
       closing_check: {{ check_id: "rc-2", status: "FAILED", node_id: "desk", commit: "abcdef1234567890",
                         failed_checks: [{{ name: "full", exit_code: 1, detail: "1 failed" }}] }} }},
  ] }});
  appState.live.mappedRuns = runs;
  const out = {{}};
  for (const run of runs) {{
    renderRunDetailPane(runs, run);
    out[run.id] = {{ open: isLiveRunOpen(run), status: run.status, raw: run.raw_status,
      check: run.closing_check && run.closing_check.status,
      html: document.getElementById("run-detail-body").innerHTML, item: renderRunListItemHtml(run, false) }};
  }}
  out;
`, ctx)));
"""
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        verifying, failed = res["r-verify"], res["r-failed"]
        self.assertEqual(
            (verifying["open"], verifying["status"], verifying["raw"], verifying["check"]),
            (True, "ACTIVE", "VERIFYING", "RUNNING"),
        )
        self.assertIn("收尾验收中", verifying["html"])  # the status pill and the banner
        self.assertIn("desk", verifying["html"])
        self.assertNotIn("data-finish-run", verifying["html"])
        self.assertEqual((failed["open"], failed["check"]), (True, "FAILED"))
        self.assertIn("收尾验收没通过", failed["html"])
        self.assertIn('data-finish-run="r-failed"', failed["html"])
        # The run list flags both, so an operator-owned run with a failed check is not missed.
        self.assertIn("收尾验收中", verifying["item"])
        self.assertIn("收尾验收没通过", failed["item"])

    def test_chat_closing_check_card_renders_fallback_reason_in_zh_and_en(self) -> None:
        """B172: closing_check card translates fallback reason codes in both zh and en, and stays plain without fallback."""
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "chat.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }},
    getElementById: () => null, querySelector: () => null, addEventListener: () => {{}} }},
  localStorage: {{ getItem: () => "zh", setItem: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, String, Promise, Error, Object,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext(`
  const plain = {{ seq: 1, kind: "closing_check", node_id: "n1" }};
  const offline = {{ seq: 2, kind: "closing_check", node_id: "n2", preferred_node_id: "n1", fallback_reason: "offline" }};
  const prep = {{ seq: 3, kind: "closing_check", node_id: "n2", preferred_node_id: "n1", fallback_reason: "prepare_unsupported" }};
  setLang("zh", {{ persist: false, rerender: false }});
  const zh = {{ plain: chatCardHtml(plain), offline: chatCardHtml(offline), prep: chatCardHtml(prep) }};
  setLang("en", {{ persist: false, rerender: false }});
  const en = {{ plain: chatCardHtml(plain), offline: chatCardHtml(offline), prep: chatCardHtml(prep) }};
  ({{ zh, en }});
`, ctx)));
"""
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertNotIn("chat-event-body", res["zh"]["plain"])
        self.assertIn("原计划在 n1 上跑（离线），已改用 n2", res["zh"]["offline"])
        self.assertIn("原计划在 n1 上跑（不支持准备环境命令），已改用 n2", res["zh"]["prep"])
        self.assertIn("Planned for n1 (offline); running on n2 instead", res["en"]["offline"])
        self.assertIn("Planned for n1 (does not support prepare commands); running on n2 instead", res["en"]["prep"])


if __name__ == "__main__":
    unittest.main()
