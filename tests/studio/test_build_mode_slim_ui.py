"""Tests for F37 Step 5: Build Mode slimming, §8 item preservation, summary + collapsible advanced config, sync banner."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
STYLES_CSS = STUDIO_STATIC / "styles.css"
JS_DIR = STUDIO_STATIC / "js"

MOCK_DOM_JS = """
const elements = new Map();
function makeEl(id) {
  if (!elements.has(id)) {
    const classes = new Set(), attrs = {}, listeners = {};
    elements.set(id, {
      id, innerHTML: "", textContent: "", title: "", value: "", disabled: false, dataset: {},
      style: { setProperty: () => {} }, children: [], offsetWidth: 268, offsetHeight: 110,
      clientWidth: 1000, clientHeight: 700, isConnected: true, parentNode: null,
      classList: {
        toggle(c, f) { const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); },
        add(c) { classes.add(c); }, remove(c) { classes.delete(c); }, contains(c) { return classes.has(c); },
      },
      setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return attrs[k] ?? null; },
      replaceChildren(...items) { this.children = items; },
      querySelector: () => null, querySelectorAll: () => [],
      addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
      dispatch(t, value) { this.value = value; (listeners[t] || []).forEach((fn) => fn({ target: this })); },
      click() { (listeners.click || []).forEach((fn) => fn({ stopPropagation: () => {}, currentTarget: this })); },
    });
  }
  return elements.get(id);
}
"""


def _run_node(files: list[str], body_js: str) -> dict:
    script = f"""
const fs = require("fs"), vm = require("vm");
{MOCK_DOM_JS}
const ctx = {{
  document: {{ documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }}, getElementById: makeEl, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}} }},
  CSS: {{ escape: (s) => String(s) }}, Date, Math, Map, Set, Number, Array, JSON,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  collectInfraHostIds: () => ["n1"], bindTextInput: () => {{}}, scheduleSave: () => {{}},
  renderDiagnosticResultCard: () => "", openDispatchModal: () => {{}}, openNodeHub: () => {{}}, openSyncModal: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
Promise.resolve(vm.runInContext(`(() => {{\n{body_js}\n}})()`, ctx)).then((out) => process.stdout.write(JSON.stringify(out)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class BuildModeSlimStaticDomTests(unittest.TestCase):
    def test_left_palette_and_toolbar_and_canvas_settings_modal(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        left_html = re.search(r'<aside id="sidebar-left".*?</aside>', html, re.S).group(0)
        for tok in (
            'id="btn-add-agent"', 'data-add-card="agent"', "＋ Agent",
            'id="btn-add-project"', 'data-add-card="project"', "＋ 项目",
            'id="btn-add-env"', 'data-add-card="env"', "＋ 环境",
            'id="btn-add-machine"', "＋ 接入一台机器",
            'id="edge-legend"', "连线图例", "实线：可以派活", "虚线：可以改代码 / 只读",
        ):
            self.assertIn(tok, left_html)
        for removed in ('id="inv-agents"', 'id="inv-projects"', 'id="inv-envs"', "legend-bar"):
            self.assertNotIn(removed, left_html)
        self.assertIn('getElementById("btn-add-machine")?.addEventListener("click", () => openNodeHub("pair"))', (JS_DIR / "bootstrap.js").read_text(encoding="utf-8"))

        for tok in ('id="canvas-dropdown-wrap"', 'id="btn-canvas-dropdown"', 'id="canvas-dropdown-menu"', 'id="sync-prompt-banner"', 'id="sync-prompt-banner-text"', 'id="btn-sync-prompt-banner"', 'id="canvas-settings-modal"', 'id="canvas-settings-body"'):
            self.assertIn(tok, html)
        for removed in ('id="btn-node-hub"', 'id="btn-update-prompts"', 'id="stale-badge"', 'id="canvas-tabs"'):
            self.assertNotIn(removed, html)
        css = STYLES_CSS.read_text(encoding="utf-8")
        for sel in (".canvas-dropdown-trigger", ".canvas-dropdown-item", ".sync-prompt-banner", ".palette-add-btn", ".inspector-advanced-summary"):
            self.assertIn(sel, css)


    def test_focus_banner_takes_its_own_row_above_the_canvas(self) -> None:
        """B122: the banner sat inside the viewport, floating over the cards at the top of the canvas."""
        html = INDEX_HTML.read_text(encoding="utf-8")
        area = html[html.index('<main class="canvas-area">'):]
        self.assertLess(area.index('id="focus-banner"'), area.index('id="canvas-viewport"'))
        rule = re.search(r"^\.focus-banner \{(.*?)\}", STYLES_CSS.read_text(encoding="utf-8"), re.S | re.M).group(1)
        self.assertNotIn("position", rule)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class BuildModeSlimBehaviorTests(unittest.TestCase):
    def test_live_state_shows_only_on_the_card_with_the_agents_own_id(self) -> None:
        """B122: a Brain card added by hand showed the state of an executor that has no card."""
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js")],
            """
appState.live.connected = true;
appState.live.workers = [
  { agent_id: "local-mock-1", executor_type: "mock", health: "READY", node_id: "n1" },
  { agent_id: "local-claude-1", executor_type: "claude_code", health: "READY", node_id: "n1" },
];
const brain = { id: "agent-ab12", kind: "agent", name: "Claude Code", role: "brain", provider: { type: "claude_code" } };
const mock = { id: "local-mock-1", kind: "agent", name: "Mock", provider: { type: "mock" } };
appState.data = {
  active_canvas_id: "c1", inventory: { agents: [brain, mock], projects: [], envs: [] },
  canvases: [{ id: "c1", name: "c", cards: [{ entity_id: brain.id, kind: "agent" }, { entity_id: mock.id, kind: "agent" }], edges: [] }],
};
const run = { run_id: "r1", tasks: [{ task_id: "t1", target_agent: "local-claude-1" }, { task_id: "t2", target_agent: "local-mock-1" }] };
return {
  brain: getEffectiveAgentStatus(brain).state, mock: getEffectiveAgentStatus(mock).state,
  assignees: normalizeBrokerRuns({ runs: [run] })[0].tasks.map((task) => task.assignee_agent_id),
};
""",
        )
        self.assertEqual(res, {"brain": "OFFLINE", "mock": "IDLE", "assignees": [None, "local-mock-1"]})

    def test_brain_activation_node_is_the_cards_own_or_the_only_online_one(self) -> None:
        """B122: a Brain card added by hand activates on a single machine; with several online nobody guesses."""
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "infra.js")],
            """
const node = (node_id, node_status = "ONLINE") => ({ node_id, node_status, executors: [], configured_executors: [] });
const byHand = { id: "agent-ab12", kind: "agent", connector: { type: "local", endpoint: "local://agent" } };
const fromHub = { id: "my-claude", kind: "agent", connector: { type: "local", endpoint: "desk://my-claude" } };
const choose = (agent, nodes) => { appState.nodeHub.nodes = nodes; return chooseBrainActivationNode(agent); };
return {
  single: choose(byHand, [node("laptop"), node("desk", "OFFLINE")]),
  several: choose(byHand, [node("laptop"), node("desk")]),
  named: choose(fromHub, [node("laptop"), node("desk")]),
  namedOffline: choose(fromHub, [node("laptop"), node("desk", "OFFLINE")]),
};
""",
        )
        self.assertEqual(res["single"], {"nodeId": "laptop"})
        self.assertEqual(res["several"], {"nodeId": "", "reason": "ambiguous"})
        self.assertEqual(res["named"], {"nodeId": "desk"})
        self.assertEqual(res["namedOffline"], {"nodeId": "", "reason": "offline", "named": "desk"})

    def test_canvas_cards_slim_and_real_status_lines(self) -> None:
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "canvas.js", "cards.js")],
            """
const nowIso = new Date().toISOString();
const futureIso = new Date(Date.now() + 2 * 60 * 60 * 1000).toISOString();
appState.studioMode = "build"; appState.live.connected = true; appState.live.projectId = "p1";
appState.live.workers = [
  { agent_id: "ag-idle", executor_type: "codex", health: "READY", node_id: "n1", model_hint: "gpt-x" },
  { agent_id: "ag-busy", executor_type: "agy", health: "BUSY", node_id: "n1" },
  { agent_id: "ag-quota", executor_type: "claude_code", health: "READY", node_id: "n1", account: { auth_mode: "subscription", checked_at: nowIso, windows: [{ name: "5h", remaining_percent: 0, resets_at: futureIso }] } },
  { agent_id: "ag-off", executor_type: "codex", health: "OFFLINE", node_id: "n2" },
];
appState.live.mappedRuns = [{ id: "r1", code: "R1", title: "B1", status: "ACTIVE", color: "var(--run-1)", tasks: [{ id: "t1", code: "T1", title: "更新 README", status: "RUNNING", stage: "EXECUTING_AGENT", assignee_agent_id: "ag-busy" }] }];
loadSyncPlan = () => {}; syncPlans = new Map([["p1", { plan: { ahead: 3 } }]]);
appState.live.projects = [{ project_id: "p1", integration_commit: "c1", config: {} }, { project_id: "p2", integration_commit: null, node_import: { node_id: "laptop", status: "RUNNING", started_at: new Date(Date.now() - 3 * 60000).toISOString() } }];
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [
      { id: "ag-idle", kind: "agent", name: "Codex 空闲", provider: { type: "codex" }, connector: { type: "local" } },
      { id: "ag-busy", kind: "agent", name: "AGY 干活", provider: { type: "agy" }, connector: { type: "local" } },
      { id: "ag-quota", kind: "agent", name: "Claude 额度", provider: { type: "claude_code" }, connector: { type: "local" } },
      { id: "ag-off", kind: "agent", name: "离线 Agent", provider: { type: "codex" }, connector: { type: "local" } },
    ],
    projects: [{ id: "dir-p1", kind: "project", name: "BrainSwat", project_id: "p1", path: "/repo/bswat", worktree_mode: true },
               { id: "dir-p2", kind: "project", name: "Game", project_id: "p2", path: "" }],
    envs: [{ id: "env-1", kind: "env", name: "本机", env_type: "local", host: "", status: { state: "IDLE", latency_ms: 4 } }],
  },
  canvases: [{
    id: "c1", name: "主画布", description: "",
    cards: [
      { entity_id: "ag-idle", kind: "agent", x: 10, y: 10 }, { entity_id: "ag-busy", kind: "agent", x: 10, y: 120 },
      { entity_id: "ag-quota", kind: "agent", x: 10, y: 230 }, { entity_id: "ag-off", kind: "agent", x: 10, y: 340 },
      { entity_id: "dir-p1", kind: "project", x: 320, y: 10 }, { entity_id: "env-1", kind: "env", x: 320, y: 140 },
      { entity_id: "dir-p2", kind: "project", x: 320, y: 260 },
    ],
    edges: [
      { id: "e1", source: "ag-idle", target: "ag-busy", direction: "directed", permission: "delegate" },
      { id: "e2", source: "ag-busy", target: "dir-p1", direction: "bidirectional", permission: "worktree-rw" },
    ],
  }],
};
renderCanvas();
const nodeHtml = document.getElementById("node-layer").innerHTML;
const edgeHtml = document.getElementById("edge-layer").innerHTML;
appState.live.connected = false;
renderCanvas();
return { nodeHtml, edgeHtml, disconnectedNodeHtml: document.getElementById("node-layer").innerHTML };
""",
        )
        self.assertNotIn("node-pills", res["nodeHtml"])
        # U40: the ring of the tightest window, the reported model, and a project's reminders.
        quota_card = res["nodeHtml"].split('data-entity-id="ag-quota"')[1].split('data-entity-id="ag-off"')[0]
        self.assertIn('class="agent-account-trigger quota-ring quota-red"', quota_card)
        self.assertEqual(res["nodeHtml"].count("quota-ring-svg"), 1)
        self.assertIn("Codex · gpt-x", res["nodeHtml"])
        self.assertIn("data-no-verification", res["nodeHtml"])
        self.assertIn("3 个提交待交付", res["nodeHtml"])
        self.assertEqual(res["nodeHtml"].count("node-card-flags"), 1)
        for gone in ("quota-ring", "node-card-flags"):
            self.assertNotIn(gone, res["disconnectedNodeHtml"])
        self.assertNotIn("task-chip", res["nodeHtml"])
        for tok in ("Codex 空闲", "Codex", "空闲", "AGY 干活", "AGY", "写代码：更新 README", "Claude 额度", "Claude Code", "额度用完 · 约", "恢复", "离线 Agent", "离线", "BrainSwat", "/repo/bswat", "本机", "在线 · 4ms"):
            self.assertIn(tok, res["nodeHtml"])
        # B129: a project whose node import is still pushing says so on its card, not just its name.
        self.assertIn('node-card-status is-importing" title="正在从节点 laptop 导入，已 3 分钟"', res["nodeHtml"])
        disconnected_idle = res["disconnectedNodeHtml"].split('data-entity-id="ag-idle"')[1].split('data-entity-id="ag-busy"')[0]
        self.assertNotIn("node-card-status", disconnected_idle)
        self.assertIn('class="edge-path edge-dashed"', res["edgeHtml"])

    def test_sync_banner_and_canvas_dropdown_and_settings_modal(self) -> None:
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "canvas.js", "topology-actions.js")],
            """
appState.data = {
  active_canvas_id: "c1",
  _computed: { active_canvas_compiled: { b1: { prompt_hash: "hash-new" } } },
  inventory: { agents: [{ id: "b1", kind: "agent", name: "Brain 1", role: "brain", sync_state: {} }], projects: [], envs: [] },
  canvases: [{ id: "c1", name: "主工作画布", description: "描述", cards: [{ entity_id: "b1", kind: "agent", x: 0, y: 0 }], edges: [] }],
};
renderBuildToolbar();
const syncedHidden = document.getElementById("sync-prompt-banner").classList.contains("hidden");
// A version before session delivery wrote this Brain's block into a file and recorded where.
appState.data.inventory.agents[0].sync_state.last_sent = { prompt_hash: "hash-old", path: "/srv/brain/CLAUDE.local.md" };
appState.canvasDropdownOpen = true;
renderBuildToolbar();
const staleHidden = document.getElementById("sync-prompt-banner").classList.contains("hidden");
const staleText = document.getElementById("sync-prompt-banner-text").textContent;
const dropdownHtml = document.getElementById("canvas-dropdown-menu").innerHTML;
openCanvasSettingsModal();
return { syncedHidden, staleHidden, staleText, dropdownHtml, settingsHtml: document.getElementById("canvas-settings-body").innerHTML, settingsOpen: !document.getElementById("canvas-settings-modal").classList.contains("hidden") };
""",
        )
        self.assertTrue(res["syncedHidden"])
        self.assertFalse(res["staleHidden"])
        self.assertEqual(res["staleText"], "1 个旧的说明文件可以清除")
        # F61 ⑦: canvases are chosen in the top bar; this menu holds the canvas actions only.
        self.assertNotIn("data-canvas-id", res["dropdownHtml"])
        for tok in ('id="btn-tab-infra"', 'id="btn-new-canvas"', 'id="btn-canvas-settings"', "画布设置"):
            self.assertIn(tok, res["dropdownHtml"])
        self.assertTrue(res["settingsOpen"])
        for tok in ('id="inp-canvas-name"', 'id="inp-canvas-desc"', 'id="btn-republish-policy"', 'id="btn-export-topology"', 'id="btn-import-topology"', 'id="btn-clear-topology"'):
            self.assertIn(tok, res["settingsHtml"])

    def test_prompt_editor_keeps_drafts_until_saved_and_survives_a_failed_save(self) -> None:
        """U40: typing is a draft; saving writes every changed card once, with "" for an Agent back on its default."""
        result = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "canvas.js", "cards.js",
                                       "inspector.js", "prompt-editor.js", "inspector-agent.js")],
            """
const agent = (id, base_prompt) => ({ id, kind: "agent", name: id, role: "worker", provider: { type: "codex" }, connector: { type: "local" }, base_prompt });
appState.studioMode = "build";
appState.data = {
  active_canvas_id: "c",
  inventory: { agents: [agent("a", ""), agent("b", "Old text")], envs: [],
               projects: [{ id: "p", kind: "project", name: "P", base_prompt: "Project rules" }, { id: "q", kind: "project", name: "Q", base_prompt: "" }] },
  canvases: [{ id: "c", name: "C", cards: [["a", "agent"], ["b", "agent"], ["p", "project"], ["q", "project"]].map(([entity_id, kind]) => ({ entity_id, kind, x: 0, y: 0 })),
               edges: [{ id: "e", source: "a", target: "p", direction: "directed", permission: "worktree-rw" }] }],
  _computed: { revision: 1, default_agent_prompts: { executor: { codex: "Current preset" } } },
};
renderAll = () => {}; renderInspector = () => {}; showToast = () => {};
globalThis.window = { addEventListener: () => {} };
const settle = async () => { for (let i = 0; i < 20; i++) await null; };
const previews = [], saves = [];
apiFetch = async (url, options) => {
  previews.push(JSON.parse(options.body).agent_ids[0]);
  return { previews: [{ compiled_markdown: "Intro\\\\n  Project rules\\\\nEnd" }] };
};
let refuse = true;
saveNow = async (state) => { if (refuse) throw new Error("offline"); saves.push(state); appState.data = { ...state, _computed: appState.data._computed }; };
const el = (id) => document.getElementById(id);
return (async () => {
  const placed = (id) => promptEditorPlaced(id);
  const inventory = () => getAllInventoryMap();
  const panel = promptSummaryHtml(inventory().get("a"), placed("a"));
  openPromptEditor("a"); await settle();
  const fields = el("prompt-editor-fields").innerHTML;
  el("inp-override-prompt").dispatch("input", "Only here");
  const canvas = getActiveCanvas();
  const duringDraft = { canvas: canvas.cards[0].canvas_prompt_override || "", list: el("prompt-editor-list").innerHTML, note: el("prompt-editor-note").textContent };
  setPromptDraft(inventory().get("b"), placed("b"), "base", "Current preset");
  await savePromptEditor();
  const failed = { note: el("prompt-editor-note").textContent, drafts: promptEditorState.drafts.size, b: inventory().get("b").base_prompt };
  refuse = false;
  await savePromptEditor();
  const saved = { drafts: promptEditorState.drafts.size, count: saves.length, b: saves[0].inventory.agents[1].base_prompt, a: saves[0].canvases[0].cards[0].canvas_prompt_override };
  setPromptDraft(inventory().get("a"), placed("a"), "canvas", "Mine");
  appState.data.canvases[0].cards[0].canvas_prompt_override = "Theirs";
  renderPromptEditorState();
  const elsewhere = el("prompt-editor-note").textContent;
  promptEditorState.drafts.clear();
  openPromptEditor("p"); await settle();
  const project = el("prompt-preview-body").innerHTML;
  openPromptEditor("q"); await settle();
  return { panel, fields, duringDraft, failed, saved, elsewhere, project, previews, nobody: el("prompt-preview-body").innerHTML };
})();
""",
        )
        self.assertIn('id="prompt-status">默认</span>', result["panel"])
        self.assertIn("Current preset", result["panel"])
        self.assertIn(">Current preset</textarea>", result["fields"])
        self.assertEqual(result["duringDraft"]["canvas"], "")
        self.assertIn("未保存", result["duringDraft"]["list"])
        self.assertEqual(result["duringDraft"]["note"], "1 张卡片的修改还没保存")
        self.assertIn("offline", result["failed"]["note"])
        self.assertEqual((result["failed"]["drafts"], result["failed"]["b"]), (2, "Old text"))
        self.assertEqual(result["saved"], {"drafts": 0, "count": 1, "b": "", "a": "Only here"})
        self.assertIn("被别处改过", result["elsewhere"])
        self.assertIn('<mark class="prompt-own">  Project rules</mark>', result["project"])
        self.assertEqual(result["previews"][-1], "a")  # the project's text is shown as the Agent joined to it gets it
        self.assertIn("没有 Agent 连到这张卡片", result["nobody"])

    def test_every_existing_config_control_preserved_in_summary_or_collapsed_advanced(self) -> None:
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "live-task.js", "canvas.js", "cards.js", "project-dialog.js", "inspector.js", "prompt-editor.js", "inspector-agent.js", "deliver.js", "baseline-sync.js", "inspector-cards.js")],
            """
renderProjectVerificationForm = () => {}; renderPostMergeForm = () => {}; renderCoordinationRulesForm = () => {}; renderGithubPrForm = () => {};
const nowIso = new Date().toISOString();
appState.live.connected = true; appState.live.projectId = "p1";
appState.live.projects = [{ project_id: "p1", name: "BrainSwat", integration_commit: "abcdef123456", commits_ahead_of_main: 3, source: { kind: "local_dir", path: "/repo/bswat", is_git: true }, config: { default_verification_commands: [{ name: "pytest", cmd: "pytest -q", required: true }] } }];
appState.live.workers = [{ agent_id: "ag-brain", executor_type: "claude_code", health: "READY", node_id: "n1", max_concurrency: 2, available_models: ["claude-sonnet-4"], account: { auth_mode: "subscription", checked_at: nowIso, windows: [{ name: "5h", remaining_percent: 72 }] } }];
appState.live.brains = [{ brain_id: "brain-1", agent_id: "ag-brain", node_id: "n1", online: true, short_id: "s1", project_ids: ["p1"] }];
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [{ id: "ag-brain", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-1", provider: { type: "claude_code", model_hint: "claude-sonnet-4", reasoning_effort: "medium" }, connector: { type: "local", endpoint: "local://ag-brain", probe_target: "claude", credential_ref: "env:KEY" }, visibility_depth: "2", brain_scope: "user", brain_dir: "/repo/bswat", summary_hint: "Planner", base_prompt: "Base" }],
    projects: [{ id: "dir-p1", kind: "project", name: "BrainSwat", project_id: "p1", path: "/repo/bswat", integration_branch: "agent/integration", worktree_mode: true, summary_hint: "Main", base_prompt: "Proj" }],
    envs: [{ id: "env-1", kind: "env", name: "Prod SSH", env_type: "ssh", os: "linux", host: "10.0.0.10", port: 22, worker_node_id: "n1", credential_ref: "ssh-agent", summary_hint: "SSH", base_prompt: "Env" }],
  },
  canvases: [{
    id: "c1", name: "主工作画布", description: "",
    cards: [{ entity_id: "ag-brain", kind: "agent", x: 10, y: 10, canvas_prompt_override: "" }, { entity_id: "dir-p1", kind: "project", x: 300, y: 10, canvas_prompt_override: "" }, { entity_id: "env-1", kind: "env", x: 300, y: 200, canvas_prompt_override: "" }],
    edges: [{ id: "e1", source: "ag-brain", target: "dir-p1", direction: "bidirectional", permission: "worktree-rw", note: "rw" }],
  }],
};
const bodyEl = document.getElementById("inspector-body");
appState.selection = null; renderInspector();
const emptyTitle = document.getElementById("inspector-title").textContent, emptyHtml = bodyEl.innerHTML;
appState.selection = { type: "card", id: "ag-brain" }; renderInspector(); const agentActiveHtml = bodyEl.innerHTML;
appState.live.workers[0].available_models = []; renderInspector(); const agentCustomModelHtml = bodyEl.innerHTML;
appState.live.brains = []; renderInspector(); const agentInactiveHtml = bodyEl.innerHTML;
appState.selection = { type: "card", id: "dir-p1" }; renderInspector(); const projectHtml = bodyEl.innerHTML;
delete appState.live.projects[0].commits_ahead_of_main; renderInspector(); const projectNoAheadHtml = bodyEl.innerHTML;
appState.selection = { type: "edge", id: "e1" }; renderInspector(); const edgeHtml = bodyEl.innerHTML;
appState.selection = { type: "card", id: "env-1" }; renderInspector(); const envHtml = bodyEl.innerHTML;
return { emptyTitle, emptyHtml, agentActiveHtml, agentCustomModelHtml, agentInactiveHtml, projectHtml, projectNoAheadHtml, edgeHtml, envHtml };
""",
        )
        self.assertNotEqual(res["emptyTitle"], "项目概览")
        self.assertIn('id="inspector-empty-state"', res["emptyHtml"])
        self.assertNotIn("最近事件", res["emptyHtml"])
        self.assertNotIn('id="inp-canvas-name"', res["emptyHtml"])

        collapsed = '<details id="inspector-advanced-config" class="inspector-advanced">'
        self.assertIn(collapsed, res["agentActiveHtml"])
        self.assertNotIn(f"{collapsed[:-1]} open", res["agentActiveHtml"])
        for tok in (
            "Claude Brain", "Claude Code · n1", "剩余 72%", 'id="btn-agent-dispatch"', "给它派活",
            'id="btn-agent-open-session"', "打开会话", 'id="btn-revoke-brain"', "撤销 Brain", 'id="btn-open-brain-chat"',
            'id="inp-name"', 'id="inp-depth"', 'id="inp-provider"', 'id="inp-connector"',
            'id="sel-model-hint"', 'id="inp-reasoning-effort"', 'id="inp-agent-concurrency"', 'id="inp-agent-account-label"',
            'id="inp-cred"', 'id="inp-probe-target"', 'id="sel-agent-role"',
            'id="sel-brain-scope"', 'id="inp-brain-dir"', 'id="inp-summary-hint"', 'id="btn-sync-single"',
            'id="btn-probe-one"', 'id="btn-insp-ping"', 'id="btn-insp-probe"', 'id="btn-insp-smoke"',
            'id="btn-insp-hub"', 'id="btn-remove-canvas"', 'id="btn-delete-inv"',
        ):
            self.assertIn(tok, res["agentActiveHtml"], f"Agent inspector missing {tok}")
        self.assertNotIn('id="inp-model-custom"', res["agentActiveHtml"])
        self.assertIn('id="inp-model-custom"', res["agentCustomModelHtml"])
        self.assertIn('id="btn-activate-brain"', res["agentInactiveHtml"])

        self.assertIn(collapsed, res["projectHtml"])
        self.assertIn("集成分支比 main 新 3 个提交", res["projectHtml"])
        self.assertNotIn("集成分支比 main 新", res["projectNoAheadHtml"])
        for tok in (
            "BrainSwat", "/repo/bswat", 'id="inp-project-quick-verify"', 'value="pytest -q"',
            'id="btn-project-quick-verify-save"', 'id="land-verification-settings"', 'id="btn-sync"', "同步",
            'id="btn-deliver"', "交付", 'id="inp-dir-name"', 'id="btn-archive-project"',
            'id="default-verification-settings"', 'id="post-merge-settings"', 'id="coordination-rules-settings"',
            'id="inp-dir-path"', 'id="inp-dir-branch"', 'id="inp-dir-wt"', 'id="inp-dir-task-lang"', 'id="inp-dir-hint"',
            'id="btn-remove-canvas"', 'id="btn-delete-inv"',
        ):
            self.assertIn(tok, res["projectHtml"], f"Project inspector missing {tok}")
        # B136: the first level holds Deliver ↑ and Sync ↓ only; the verification commands moved into a collapsed
        # Settings section, and the old take-back / sync-main / sync-from-node / upstream buttons are gone.
        html = res["projectHtml"]
        settings = html.index('<details id="project-settings" class="inspector-advanced">')
        self.assertLess(html.index('id="btn-sync"'), settings)
        self.assertLess(html.index('id="btn-deliver"'), settings)
        for moved in ('id="inp-project-quick-verify"', 'id="land-verification-settings"', 'id="btn-export-integration"'):
            self.assertGreater(html.index(moved), settings, moved)
        for removed in ('id="btn-sync-integration"', 'id="btn-sync-from-node"', 'id="btn-upstream-sync"',
                        'id="btn-upstream-check"', "同步 main"):
            self.assertNotIn(removed, html)

        self.assertIn(collapsed, res["edgeHtml"])
        for tok in ('id="inp-edge-dir"', 'id="inp-edge-perm"', 'id="btn-delete-edge"', 'id="inp-edge-note"', 'id="btn-swap-edge"'):
            self.assertIn(tok, res["edgeHtml"], f"Edge inspector missing {tok}")

        self.assertIn(collapsed, res["envHtml"])
        # U40: what is changed often is on the panel's first screen, above every collapsed section.
        for html, tokens in (
            (res["agentActiveHtml"], ('id="sel-model-hint"', 'id="inp-reasoning-effort"', 'id="sel-agent-role"')),
            (res["projectHtml"], ('id="btn-row-verify"', 'id="btn-row-timer"', 'id="inp-dir-task-lang"')),
            (res["envHtml"], ('id="inp-env-workdir"', 'id="inp-env-exclusive"')),
        ):
            for tok in (*tokens, 'id="btn-open-prompt-editor"'):
                self.assertEqual(html.count(tok), 1, tok)
                self.assertLess(html.index(tok), html.index("<details"), tok)
        for tok in (
            'id="btn-open-env-terminal"', 'id="btn-probe-env"', 'id="inp-env-worker-node"', 'id="btn-sync-env-mcp"',
            'id="inp-env-name"', 'id="inp-env-type"', 'id="inp-env-os"', 'id="inp-env-host"', 'id="inp-env-port"',
            'id="inp-env-cred"', 'id="inp-env-hint"',
            'id="btn-remove-canvas"', 'id="btn-delete-inv"',
        ):
            self.assertIn(tok, res["envHtml"], f"Env inspector missing {tok}")

    def test_agent_env_edge_inspect_only_note_toggles_on_permission_change_and_i18n(self) -> None:
        """B64: Agent-Env edge shows a non-isolation note only for inspect-only, updating immediately on change."""
        res = _run_node(
            [str(JS_DIR / n) for n in ("i18n.js", "core.js", "inspector.js")],
            """
renderCanvas = () => {};
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [{ id: "ag-1", kind: "agent", name: "Agent 1" }],
    projects: [{ id: "dir-1", kind: "project", name: "Proj 1" }],
    envs: [{ id: "env-1", kind: "env", name: "Env 1" }],
  },
  canvases: [{
    id: "c1", name: "Main", description: "",
    cards: [
      { entity_id: "ag-1", kind: "agent", x: 0, y: 0 },
      { entity_id: "dir-1", kind: "project", x: 100, y: 0 },
      { entity_id: "env-1", kind: "env", x: 200, y: 0 },
    ],
    edges: [
      { id: "e-env", source: "ag-1", target: "env-1", direction: "bidirectional", permission: "inspect-only", note: "" },
      { id: "e-proj", source: "ag-1", target: "dir-1", direction: "bidirectional", permission: "read-only", note: "" },
    ],
  }],
};
const bodyEl = document.getElementById("inspector-body");
setLang("zh");
appState.selection = { type: "edge", id: "e-env" };
renderInspector();
const zhInspectHtml = bodyEl.innerHTML;

document.getElementById("inp-edge-perm").dispatch("change", "exec");
const afterExecHtml = bodyEl.innerHTML;

document.getElementById("inp-edge-perm").dispatch("change", "hosted-on");
const afterHostedHtml = bodyEl.innerHTML;

document.getElementById("inp-edge-perm").dispatch("change", "inspect-only");
const afterBackToInspectHtml = bodyEl.innerHTML;

setLang("en");
renderInspector();
const enInspectHtml = bodyEl.innerHTML;

appState.selection = { type: "edge", id: "e-proj" };
renderInspector();
const projEdgeHtml = bodyEl.innerHTML;

return {
  zhInspectHtml,
  afterExecHtml,
  afterHostedHtml,
  afterBackToInspectHtml,
  enInspectHtml,
  projEdgeHtml,
  zhText: I18N_MESSAGES.zh["insp.edgeInspectNote"],
  enText: I18N_MESSAGES.en["insp.edgeInspectNote"],
};
""",
        )
        self.assertIn('id="edge-inspect-note"', res["zhInspectHtml"])
        self.assertIn(res["zhText"], res["zhInspectHtml"])
        self.assertNotIn('id="edge-inspect-note"', res["afterExecHtml"])
        self.assertNotIn('id="edge-inspect-note"', res["afterHostedHtml"])
        self.assertIn('id="edge-inspect-note"', res["afterBackToInspectHtml"])
        self.assertIn(res["zhText"], res["afterBackToInspectHtml"])
        self.assertIn('id="edge-inspect-note"', res["enInspectHtml"])
        self.assertIn(res["enText"], res["enInspectHtml"])
        self.assertNotIn('id="edge-inspect-note"', res["projEdgeHtml"])


if __name__ == "__main__":
    unittest.main()
