"""Tests for F37 Step 1: Studio Run/Build dual-mode shell, topbar tokens, DOM hygiene, default mode & hash sync."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN, _contrast_ratio, _extract_theme_blocks, _parse_vars, _strip_css_comments

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
STYLES_CSS = STUDIO_STATIC / "styles.css"
JS_DIR = STUDIO_STATIC / "js"

CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
REQUIRED_TOPBAR_TOKENS = {
    "--head", "--head-ink", "--head-ink2", "--head-line", "--head-line2",
    "--head-surface", "--head-hover", "--head-solid", "--head-on-solid",
    "--head-solid-hover", "--head-ok", "--head-danger",
}
REMOVED_LEGACY_IDS = {
    "run-strip", "run-pills", "live-archived-toggle-wrap", "chk-include-archived",
    "btn-live-refresh", "btn-toggle-drawer", "dag-drawer", "dag-drawer-title",
    "dag-drawer-controls", "dag-drawer-body", "dag-tab-dag", "dag-tab-session",
    "dag-tab-session-badge", "btn-drawer-tall",
    "run-task-pane", "run-task-title", "run-task-body",
    "live-run-modal", "handoff-brain-modal", "live-task-modal",
}

MOCK_EL_JS = """
function makeEl(id) {
  const classes = new Set(), attrs = {}, listeners = {};
  return {
    id, innerHTML: "", textContent: "", title: "", disabled: false, dataset: {}, children: [],
    classList: {
      toggle(c, f) { const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); },
      add(c) { classes.add(c); }, remove(c) { classes.delete(c); }, contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return attrs[k] ?? null; },
    replaceChildren(...items) { this.children = items; },
    querySelector: () => null, querySelectorAll: () => [],
    addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn()); },
  };
}
"""


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class StudioShellDomAndCssTests(unittest.TestCase):
    def test_topbar_and_build_toolbar_layout_in_index_html(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        header_match = re.search(r'<header class="topbar">.*?</header>', html, re.S)
        self.assertIsNotNone(header_match)
        header_html = header_match.group(0)

        ordered = [
            "BrainSwat Studio", 'id="mode-switch"', 'id="btn-mode-run"', 'id="btn-mode-build"',
            'id="topbar-canvas"', 'id="live-run-project"', 'id="broker-conn"', 'id="btn-topbar-inbox"', 'id="btn-theme-toggle"', 'id="btn-new-run"',
        ]
        positions = [header_html.find(m) for m in ordered]
        for marker, pos in zip(ordered, positions):
            self.assertGreater(pos, -1, f"Topbar missing {marker}")
        self.assertEqual(positions, sorted(positions))

        for forbidden in ('id="btn-node-hub"', 'id="btn-update-prompts"', 'id="canvas-tabs"', 'id="btn-new-canvas"', 'id="btn-canvas-dropdown"', 'id="sync-prompt-banner"'):
            self.assertNotIn(forbidden, header_html)

        toolbar_match = re.search(r'<div id="build-toolbar" class="build-toolbar">.*?<!-- Main 3-Column Studio Body -->', html, re.S)
        self.assertIsNotNone(toolbar_match)
        for expected in ('id="canvas-dropdown-wrap"', 'id="btn-canvas-dropdown"', 'id="canvas-dropdown-menu"', 'id="sync-prompt-banner"', 'id="btn-sync-prompt-banner"'):
            self.assertIn(expected, toolbar_match.group(0))

        for col in ('id="run-workspace"', 'id="run-list-pane"', 'id="run-detail-pane"', 'id="run-inbox-pane"', 'id="task-drawer"'):
            self.assertIn(col, html)

        boot_pos = html.find('src="/js/bootstrap.js"')
        for src in ('src="/js/task-status.js"', 'src="/js/task-drawer.js"', 'src="/js/modes.js"', 'src="/js/inbox.js"', 'src="/js/run-mode.js"'):
            pos = html.find(src)
            self.assertGreater(pos, -1)
            self.assertLess(pos, boot_pos)

    def test_removed_strip_and_drawer_dom_and_all_js_element_ids_exist(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        html_ids = set(re.findall(r"""\bid=["']([^"']+)["']""", html))
        self.assertEqual(REMOVED_LEGACY_IDS & html_ids, set())

        js_files = sorted(JS_DIR.glob("*.js"))
        all_js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)
        known_ids = html_ids | set(re.findall(r"""\bid=["']([^"'${]+)["']""", all_js)) | set(re.findall(r"""\.id\s*=\s*["']([^"']+)["']""", all_js))

        get_id_re = re.compile(r"""(?:getElementById|\$)\(\s*["']([^"']+)["']\s*\)""")
        missing, legacy = [], []
        for js_path in js_files:
            for m in get_id_re.finditer(js_path.read_text(encoding="utf-8")):
                eid = m.group(1)
                if eid in REMOVED_LEGACY_IDS:
                    legacy.append(f"{js_path.name}: {eid}")
                if eid not in known_ids:
                    missing.append(f"{js_path.name}: {eid}")
        self.assertEqual(legacy, [])
        self.assertEqual(missing, [])

    def test_topbar_dedicated_variables_contrast_and_css_isolation(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        dark_m, light_m = _extract_theme_blocks(css)
        for label, theme_vars in (("dark", _parse_vars(dark_m.group(1))), ("light", _parse_vars(light_m.group(1)))):
            self.assertFalse(REQUIRED_TOPBAR_TOKENS - set(theme_vars))
            for fg in ("--head-ink", "--head-ink2", "--head-danger"):
                for bg in ("--head", "--head-surface"):
                    ratio = _contrast_ratio(theme_vars[fg], theme_vars[bg])
                    self.assertGreaterEqual(ratio, 4.5, f"{label} {fg} on {bg}: {ratio:.2f}:1")

        clean = _strip_css_comments(css)
        topbar_sel_re = re.compile(
            r"(?:^|,\s*)(?:\.topbar\b|\.brand(?:-logo|-title)?\b|\.mode-switch(?:-btn)?\b|\.broker-conn(?:-dot)?\b(?!-popover)|\.theme-toggle-btn\b)"
        )
        violations = [
            f"{m.group(1).strip()} uses {v}"
            for m in CSS_RULE_RE.finditer(clean)
            if topbar_sel_re.search(m.group(1).strip())
            for v in re.findall(r"var\((--[a-zA-Z0-9_-]+)", m.group(2))
            if not v.startswith("--head")
        ]
        self.assertEqual(violations, [])


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class StudioModesBehaviorTests(unittest.TestCase):
    def test_default_mode_rule_for_canvas_card_combinations(self) -> None:
        script = f"""
const fs = require("fs"), vm = require("vm"), ctx = {{}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(JS_DIR / "modes.js"))}, "utf8"), ctx);
process.stdout.write(JSON.stringify(vm.runInContext(`({{
  emptyCanvas: determineDefaultStudioMode({{ cards: [] }}),
  onlyAgent: determineDefaultStudioMode({{ cards: [{{ entity_id: "a1", kind: "agent" }}] }}),
  onlyProject: determineDefaultStudioMode({{ cards: [{{ entity_id: "p1", kind: "project" }}] }}),
  agentAndProject: determineDefaultStudioMode({{ cards: [{{ entity_id: "a1", kind: "agent" }}, {{ entity_id: "p1", kind: "project" }}] }}),
  fromStateActive: determineDefaultStudioMode({{
    active_canvas_id: "c2",
    canvases: [
      {{ id: "c1", cards: [{{ entity_id: "a1", kind: "agent" }}, {{ entity_id: "p1", kind: "project" }}] }},
      {{ id: "c2", cards: [{{ entity_id: "a1", kind: "agent" }}] }},
    ],
  }}),
}})`, ctx)));
"""
        res = _run_node(script)
        self.assertEqual(res, {
            "emptyCanvas": "build", "onlyAgent": "build", "onlyProject": "build",
            "agentAndProject": "run", "fromStateActive": "build",
        })

    def test_hash_and_mode_bidirectional_sync_and_shared_state(self) -> None:
        script = f"""
const fs = require("fs"), vm = require("vm");
{MOCK_EL_JS}
const els = {{}};
const getEl = (id) => (els[id] ||= makeEl(id));
const winListeners = {{}};
let currentHash = "", fetchCalls = 0;
const ctx = {{
  appState: {{
    studioMode: "build", focusedRunId: "run-1",
    selection: {{ type: "task", runId: "run-1", taskId: "t-1" }},
    runMode: {{ detailView: "list", completedExpanded: false, moreMenuOpen: false }},
    data: {{ active_canvas_id: "c1", canvases: [{{ id: "c1", cards: [{{ entity_id: "a1", kind: "agent" }}, {{ entity_id: "p1", kind: "project" }}] }}] }},
  }},
  document: {{ documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }}, getElementById: getEl }},
  window: {{
    location: {{ get hash() {{ return currentHash; }}, set hash(v) {{ currentHash = String(v); }} }},
    addEventListener(t, fn) {{ (winListeners[t] ||= []).push(fn); }},
  }},
  history: {{ replaceState(_s, _t, url) {{ currentHash = String(url); }} }},
  renderAll: () => {{}}, refreshLiveSnapshot: () => {{ fetchCalls += 1; }},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(JS_DIR / "modes.js"))}, "utf8"), ctx);

const initMode = vm.runInContext("initStudioMode(appState.data);", ctx);
const initHash = currentHash;
els["btn-mode-build"].click();
const afterBuild = {{
  mode: ctx.appState.studioMode, hash: currentHash,
  runHidden: els["run-workspace"].classList.contains("hidden"),
  buildHidden: els["build-workspace"].classList.contains("hidden"),
  focusedRunId: ctx.appState.focusedRunId, selection: ctx.appState.selection, fetchCalls,
}};
currentHash = "#run";
(winListeners.hashchange || []).forEach((fn) => fn());
const afterBack = {{ mode: ctx.appState.studioMode, runHidden: els["run-workspace"].classList.contains("hidden") }};
currentHash = "#build";
const refreshedMode = vm.runInContext("initStudioMode(appState.data);", ctx);
process.stdout.write(JSON.stringify({{ initMode, initHash, afterBuild, afterBack, refreshedMode }}));
"""
        res = _run_node(script)
        self.assertEqual((res["initMode"], res["initHash"]), ("run", "#run"))
        self.assertEqual(res["afterBuild"]["mode"], "build")
        self.assertEqual(res["afterBuild"]["hash"], "#build")
        self.assertTrue(res["afterBuild"]["runHidden"])
        self.assertFalse(res["afterBuild"]["buildHidden"])
        self.assertEqual(res["afterBuild"]["focusedRunId"], "run-1")
        self.assertEqual(res["afterBuild"]["selection"], {"type": "task", "runId": "run-1", "taskId": "t-1"})
        self.assertEqual(res["afterBuild"]["fetchCalls"], 0)
        self.assertEqual(res["afterBack"], {"mode": "run", "runHidden": False})
        self.assertEqual(res["refreshedMode"], "build")

    def test_run_mode_list_completed_collapse_detail_dag_and_online_counts(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "task-status.js", "task-drawer.js", "canvas.js", "dag.js", "inspector.js", "modes.js", "run-mode.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
{MOCK_EL_JS}
const els = {{}};
const getEl = (id) => (els[id] ||= makeEl(id));
const ctx = {{
  Option: function(text, value, _d, selected) {{ return {{ text, value, selected: Boolean(selected) }}; }},
  document: {{ documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }}, getElementById: getEl, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  collectInfraHostIds: () => ["n1", "n2"],
  taskDiffState: {{ key: null }}, resetTaskDiffState: () => {{}}, renderTaskDiffCardHtml: () => "",
  bindTaskDiffCard: () => {{}}, verificationCommandRowHtml: () => "", bindVerificationCommandList: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

process.stdout.write(JSON.stringify(vm.runInContext(`
  appState.data = {{
    active_canvas_id: "c1",
    canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-agy", kind: "agent" }}, {{ entity_id: "pc1", kind: "project" }}], edges: [] }}],
    inventory: {{ agents: [{{ id: "win-agy", kind: "agent", name: "Win AGY" }}], projects: [{{ id: "pc1", kind: "project", name: "BrainSwat", project_id: "multi-agent" }}], envs: [] }},
  }};
  appState.studioMode = "run";
  appState.live.connected = true;
  appState.live.projectId = "multi-agent";
  appState.live.projects = [{{ project_id: "multi-agent", name: "BrainSwat" }}, {{ project_id: "other", name: "Other" }}];
  appState.live.workerNodes = [{{ node_id: "n1", node_status: "ONLINE" }}, {{ node_id: "n2", node_status: "ONLINE" }}, {{ node_id: "n3", node_status: "OFFLINE" }}];
  appState.live.workers = [{{ agent_id: "win-agy", executor_type: "agy", health: "READY", node_id: "n1" }}, {{ agent_id: "codex-1", executor_type: "codex", health: "BUSY", node_id: "n2" }}, {{ agent_id: "c1", executor_type: "claude_code", health: "OFFLINE", node_id: "n3" }}];
  appState.live.mappedRuns = normalizeBrokerRuns({{
    project_id: "multi-agent",
    runs: [
      {{
        run_id: "r-active", title: "进行中批次", goal: "g", status: "ACTIVE", autonomy: "semi",
        owner_brain_id: "claude-brain", started_at: new Date(Date.now() - 12 * 60 * 1000).toISOString(),
        tasks: [
          {{ task_id: "t1", title: "已完成任务", task_type: "IMPLEMENT", status: "ACCEPTED", target_agent: "win-agy" }},
          {{ task_id: "t2", title: "执行中任务", task_type: "IMPLEMENT", status: "RUNNING", target_agent: "win-agy" }},
          {{ task_id: "t3", title: "排队任务", task_type: "TEST", status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "agent_busy", agent_id: "win-agy" }} }},
        ],
      }},
      {{ run_id: "r-done", title: "历史完成批次", goal: "old", status: "COMPLETED", tasks: [{{ task_id: "t9", title: "旧任务", task_type: "IMPLEMENT", status: "ACCEPTED", target_agent: "win-agy" }}] }},
    ],
  }});
  renderTopbar();
  renderRunMode({{ forceTaskInspector: true }});
  const collapsed = document.getElementById("run-list-body").innerHTML;
  const detail = document.getElementById("run-detail-body").innerHTML;
  appState.runMode.completedExpanded = true;
  renderRunMode({{ forceTaskInspector: false }});
  const expanded = document.getElementById("run-list-body").innerHTML;
  appState.runMode.detailView = "dag";
  renderRunMode({{ forceTaskInspector: false }});
  ({{
    connLabel: document.getElementById("broker-conn-label").textContent,
    canvasOptions: document.getElementById("topbar-canvas").children,
    projectFieldHidden: document.getElementById("topbar-project-field").classList.contains("hidden"),
    collapsed, expanded, detail,
    dag: document.getElementById("run-dag-container").innerHTML,
  }});
`, ctx)));
"""
        res = _run_node(script)
        self.assertEqual(res["connLabel"], "2 台机器 · 2 个 Agent 在线")
        # F61 ⑦: the top bar lists canvases with their projects; a canvas with one project has no project selector.
        self.assertEqual(res["canvasOptions"], [{"text": "Main · BrainSwat", "value": "c1", "selected": True}])
        self.assertTrue(res["projectFieldHidden"])
        for tok in ("进行中批次", "1 / 3 完成", "run-seg-accepted", "run-seg-active", "run-seg-rest", "已完成 1 个"):
            self.assertIn(tok, res["collapsed"])
        self.assertNotIn("历史完成批次", res["collapsed"])
        self.assertIn("历史完成批次", res["expanded"])
        for tok in ("负责：Brain claude-brain", "自主：半自动", "已用", 'id="btn-run-more-menu"', 'id="btn-run-view-list"', 'id="btn-run-view-dag"', "ts-dot-RUNNING", "排队：win-agy 正在忙"):
            self.assertIn(tok, res["detail"])
        for tok in ("swimlane-wrap", "dag-task-card", "执行中任务"):
            self.assertIn(tok, res["dag"])


if __name__ == "__main__":
    unittest.main()
