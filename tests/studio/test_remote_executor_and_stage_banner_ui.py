"""Tests for B71 (remote executor add-to-canvas config & model sync) and B77 (stage-aware progress banner)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS_DIR = STUDIO_STATIC / "js"


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class B71RemoteExecutorCanvasConfigTests(unittest.TestCase):
    def test_add_live_executor_to_canvas_remote_and_local_defaults(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "infra.js", "live.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}} }},
  fetch: async () => ({{ ok: true, status: 200, json: async () => ({{ ok: true, state: appState.data }}) }}),
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  defaultAgentPrompt: () => "prompt",
  defaultPromptRoleFor: () => "executor",
  placeCardOnCanvas: (canvas, entityId, kind) => {{ canvas.cards.push({{ entity_id: entityId, kind }}); }},
  saveNow: async () => {{}},
  renderAll: () => {{}},
  closeNodeHub: () => {{}},
  renderNodeHubModal: () => {{}},
  showToast: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext("saveNow = async () => {{}}; showToast = () => {{}};", ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
      inventory: {{
        agents: [],
        projects: [],
        envs: [
          {{ id: "env-broker-local", name: "Local Linux", env_type: "local", worker_node_id: "" }},
          {{ id: "env-win-desktop", name: "Win Desktop", env_type: "local", worker_node_id: "node-win-1" }},
        ],
      }},
    }};
    appState.nodeHub.nodes = [
      {{ node_id: "node-win-1", host_os: "windows", network_mode: "tailscale", tailscale_ip: "100.100.20.2" }},
      {{ node_id: "remote-no-ip", host_os: "windows", network_mode: "tailscale", tailscale_ip: "127.0.0.1" }},
      {{ node_id: "local-worker", host_os: "linux", network_mode: "local", tailscale_ip: "127.0.0.1", is_embedded: true }},
    ];

    // 1) Remote tailscale executor with IP and matching host env
    await addLiveExecutorToCanvas(
      {{ agent_id: "win-codex", name: "Codex", executor_type: "codex", binary: "codex" }},
      appState.nodeHub.nodes[0]
    );
    // 2) Remote tailscale executor without non-loopback IP and without any env bound to that node
    await addLiveExecutorToCanvas(
      {{ agent_id: "win-agy", name: "AGY", executor_type: "agy", binary: "agy.exe", model_hint: "agy" }},
      appState.nodeHub.nodes[1]
    );
    // 3) Remote executor with an explicit real model_hint preserves it
    await addLiveExecutorToCanvas(
      {{ agent_id: "win-codex-pro", name: "Codex Pro", executor_type: "codex", binary: "codex", model_hint: "gpt-5.3-codex" }},
      appState.nodeHub.nodes[0]
    );
    // 4) Local embedded executor
    await addLiveExecutorToCanvas(
      {{ agent_id: "local-codex", name: "Local Codex", executor_type: "codex", binary: "codex" }},
      appState.nodeHub.nodes[2]
    );
    // 5) Partial nodeInfo (node_id only) still resolves full node from nodeHub.nodes
    await addLiveExecutorToCanvas(
      {{ agent_id: "win-claude", name: "Claude", executor_type: "claude_code", binary: "/usr/bin/claude", model_hint: "/usr/bin/claude" }},
      {{ node_id: "node-win-1" }}
    );

    const byId = Object.fromEntries(appState.data.inventory.agents.map((a) => [a.id, a]));
    return byId;
  }})()`, ctx);
  process.stdout.write(JSON.stringify(res));
}})();
"""
        res = _run_node(script)

        # Remote tailscale executor with IP
        win_codex = res["win-codex"]
        self.assertEqual(win_codex["provider"]["model_hint"], "")
        self.assertEqual(win_codex["connector"]["type"], "tailscale_worker")
        self.assertEqual(win_codex["connector"]["probe_target"], "100.100.20.2")
        self.assertEqual(win_codex["connector"]["host_env_id"], "env-win-desktop")

        # Remote tailscale executor without IP & without node env
        win_agy = res["win-agy"]
        self.assertEqual(win_agy["provider"]["model_hint"], "")
        self.assertEqual(win_agy["connector"]["type"], "tailscale_worker")
        self.assertEqual(win_agy["connector"]["probe_target"], "remote-no-ip")
        self.assertEqual(win_agy["connector"]["host_env_id"], "")

        # Real model_hint preserved
        self.assertEqual(res["win-codex-pro"]["provider"]["model_hint"], "gpt-5.3-codex")

        # Local embedded executor
        local_codex = res["local-codex"]
        self.assertEqual(local_codex["provider"]["model_hint"], "")
        self.assertEqual(local_codex["connector"]["type"], "local")
        self.assertEqual(local_codex["connector"]["probe_target"], "codex")
        self.assertEqual(local_codex["connector"]["host_env_id"], "env-broker-local")

        # Partial nodeInfo resolved from nodeHub.nodes; CLI path stripped from model_hint
        win_claude = res["win-claude"]
        self.assertEqual(win_claude["provider"]["model_hint"], "")
        self.assertEqual(win_claude["connector"]["type"], "tailscale_worker")
        self.assertEqual(win_claude["connector"]["probe_target"], "100.100.20.2")
        self.assertEqual(win_claude["connector"]["host_env_id"], "env-win-desktop")

    def test_effort_options_match_worker_adapters(self) -> None:
        from ma_worker.adapters.agy_adapter import VALID_AGY_EFFORTS
        from ma_worker.adapters.claude_code_adapter import VALID_CLAUDE_EFFORTS
        from ma_worker.adapters.codex_adapter import VALID_CODEX_EFFORTS

        result = _run_node(f"""
const fs = require("fs"), vm = require("vm");
const ctx = vm.createContext({{ document: {{ addEventListener() {{}} }}, URLSearchParams }});
for (const file of {json.dumps([str(JS_DIR / n) for n in ("i18n.js", "core.js")])})
  vm.runInContext(fs.readFileSync(file, "utf8"), ctx);
process.stdout.write(vm.runInContext(`JSON.stringify({{
  table: EFFORTS_BY_PROVIDER,
  options: Object.fromEntries(["claude_code", "agy", "codex", "acp", "custom_cli"].map(type =>
    [type, effortOptionsFor(type).map(o => o.value)])),
}})`, ctx));
""")
        for provider, levels in (
            ("agy", VALID_AGY_EFFORTS), ("claude_code", VALID_CLAUDE_EFFORTS), ("codex", VALID_CODEX_EFFORTS),
        ):
            self.assertCountEqual(result["table"][provider], levels)
            self.assertCountEqual(result["options"][provider], ["", *levels])
        self.assertEqual(result["options"]["acp"], [""])
        self.assertEqual(result["options"]["custom_cli"], ["", "low", "medium", "high", "xhigh", "max", "ultra"])

    def test_executor_model_choices_and_sync_errors(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "prompt-editor.js", "inspector-agent.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const listeners = {{}}, classes = new Set();
  return {{
    id, value: "", textContent: "", _html: "", open: false, dataset: {{}},
    classList: {{
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }},
      contains(c) {{ return classes.has(c); }}, toggle() {{}},
    }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    async dispatch(t, val) {{
      if (val !== undefined) this.value = val;
      for (const fn of listeners[t] || []) await fn({{ target: this, currentTarget: this }});
    }},
    focus() {{}}, querySelector() {{ return null; }}, querySelectorAll() {{ return []; }},
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{
      this._html = String(v);
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) {{
        if (!els[m[1]]) els[m[1]] = makeEl(m[1]);
      }}
    }},
  }};
}}
const els = {{}};
const apiCalls = [];
const toasts = [];
const ctx = {{
  els,
  makeEl,
  toasts,
  document: {{
    getElementById: (id) => (els[id] ||= makeEl(id)),
    addEventListener: () => {{}},
  }},
  fetch: async (url, opts = {{}}) => {{
    const body = opts.body ? JSON.parse(opts.body) : null;
    apiCalls.push({{ url: String(url), method: (opts.method || "GET").toUpperCase(), body }});
    if (body?.model_hint === "codex") return {{
      ok: false, status: 400,
      json: async () => ({{ detail: "Executor 'win-codex' reports gpt-5.3-codex" }}),
    }};
    return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshNodeHubData: async () => {{}},
  renderCanvas: () => {{}},
  renderInspector: () => {{}},
  renderAll: () => {{}},
  showToast: () => {{}},
  bindTextInput: () => {{}},
  topologyDeliveryText: () => "",
  renderAgentAccountHtml: () => "",
  getEffectiveAgentStatus: () => ({{ state: "IDLE" }}),
  getCanvasAgentRoleInfo: () => ({{ isBrain: false, isWorker: true }}),
  getCanvasAgentsOnActive: () => [],
  getCanvasRuns: () => [],
  renderInspectorSummaryCardHtml: () => "",
  renderBrainSessionPill: () => "",
  renderDiagnosticResultCard: () => "",
  isPresetAgentPrompt: () => true,
  defaultAgentPrompt: () => "",
  followPresetPrompt: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext("saveNow = async () => {{}}; scheduleSave = () => {{}}; showToast = (message, kind) => toasts.push({{ message, kind }});", ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    const agent = {{
      id: "win-codex",
      kind: "agent",
      name: "Codex (win-codex)",
      provider: {{ type: "codex", model_hint: "codex", reasoning_effort: "" }},
      connector: {{ type: "tailscale_worker", endpoint: "node-win-1://win-codex", probe_target: "100.100.20.2" }},
      visibility_depth: "2",
      base_prompt: "",
    }};
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-codex", kind: "agent" }}], edges: [] }}],
      inventory: {{ agents: [agent], projects: [], envs: [] }},
    }};
    appState.live.workers = [{{ agent_id: "win-codex", node_id: "node-win-1", executor_type: "codex", binary: "codex", health: "READY" }}];
    appState.nodeHub.nodes = [{{
      node_id: "node-win-1",
      configured_executors: [{{ agent_id: "win-codex", executor_type: "codex", binary: "codex" }}],
      executors: [],
    }}];

    const titleEl = makeEl("inspector-title");
    const bodyEl = makeEl("inspector-body");
    renderAgentInspector(titleEl, bodyEl, agent, appState.data.canvases[0].cards[0], appState.data.canvases[0]);

    // 1) Syncing with polluted model_hint "codex" must push "" and clear the polluted value
    await els["inp-reasoning-effort"].dispatch("change", "high");
    const modelAfterEffortSync = agent.provider.model_hint;

    // 2) Selecting a real model pushes that model name
    await els["sel-model-hint"].dispatch("change", "gpt-5.3-codex");
    const modelAfterRealSelect = agent.provider.model_hint;

    const customHtml = bodyEl.innerHTML;
    for (const key of Object.keys(els)) delete els[key];
    appState.live.workers[0].available_models = ["gpt-5.3-codex"];
    agent.provider.model_hint = "codex";
    renderAgentInspector(titleEl, bodyEl, agent, appState.data.canvases[0].cards[0], appState.data.canvases[0]);
    await els["inp-reasoning-effort"].dispatch("change", "medium");

    const reportedHtml = bodyEl.innerHTML;
    const notSent = modelSyncErrorHtml(agent.id);
    for (const key of Object.keys(els)) delete els[key];
    Object.assign(appState.live.workers[0], {{
      executor_type: "claude_code", binary: "claude", available_models: ["opus", "sonnet"], models_exhaustive: false,
    }});
    appState.nodeHub.nodes[0].configured_executors = [];
    agent.provider = {{ type: "claude_code", model_hint: "claude-opus-5-5" }};
    renderAgentInspector(titleEl, bodyEl, agent, appState.data.canvases[0].cards[0], appState.data.canvases[0]);
    await els["inp-model-custom"].dispatch("change", "claude-opus-5-5");

    const claudeHtml = bodyEl.innerHTML;
    const sentAgain = modelSyncErrorHtml(agent.id);

    // A legacy custom card inherits its live Claude executor's effort limits.
    for (const key of Object.keys(els)) delete els[key];
    agent.provider = {{ type: "custom_cli", reasoning_effort: "ultra" }};
    renderAgentInspector(titleEl, bodyEl, agent, appState.data.canvases[0].cards[0], appState.data.canvases[0]);
    const legacyHtml = bodyEl.innerHTML;
    await els["sel-model-hint"].dispatch("change", "opus");
    const savedEffort = agent.provider.reasoning_effort;
    const syncToast = toasts.at(-1);
    const select = els["inp-reasoning-effort"];
    select.getAttribute = () => "true";
    select.removeAttribute = () => {{}};
    select.style = {{ removeProperty() {{}} }};
    await select.dispatch("change", "max");
    const warningHidden = els["effort-error"].classList.contains("hidden");
    return {{ modelAfterEffortSync, modelAfterRealSelect, customHtml, reportedHtml, notSent, sentAgain, claudeHtml,
              legacyHtml, savedEffort, syncToast, warningHidden }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, apiCalls, toasts }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["modelAfterEffortSync"], "")
        self.assertEqual(res["modelAfterRealSelect"], "gpt-5.3-codex")
        self.assertEqual(len(res["apiCalls"]), 6)
        self.assertEqual(res["apiCalls"][0]["body"]["model_hint"], "")
        self.assertEqual(res["apiCalls"][0]["body"]["reasoning_effort"], "high")
        self.assertEqual(res["apiCalls"][1]["body"]["model_hint"], "gpt-5.3-codex")
        # Polluted "codex" should not render as a custom model value in the inspector
        self.assertIn('id="inp-model-custom" class="input hidden"', res["customHtml"])
        self.assertIn('<option value="" selected>', res["customHtml"])
        self.assertNotIn('value="__custom__"', res["reportedHtml"])
        self.assertNotIn('id="inp-model-custom"', res["reportedHtml"])
        self.assertIn('<option value="codex" selected disabled>codex</option>', res["reportedHtml"])
        self.assertIn('aria-invalid="true" aria-describedby="model-hint-error" style="color:var(--danger-ink)"', res["reportedHtml"])
        self.assertIn('<option value="gpt-5.3-codex"', res["reportedHtml"])
        self.assertEqual(res["apiCalls"][2]["body"]["model_hint"], "codex")
        errors = [toast["message"] for toast in res["toasts"] if toast["kind"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("Executor 'win-codex' reports gpt-5.3-codex", errors[0])
        # U40: the panel says the Agent still runs the old setting, with a retry, until a send succeeds.
        self.assertIn('id="btn-retry-model-sync"', res["notSent"])
        self.assertEqual(res["sentAgain"], "")
        self.assertIn('<option value="opus"', res["claudeHtml"])
        self.assertIn('<option value="__custom__" selected>', res["claudeHtml"])
        self.assertIn('value="claude-opus-5-5"', res["claudeHtml"])
        self.assertNotIn('aria-invalid="true"', res["claudeHtml"])
        self.assertNotIn('id="model-hint-error"', res["claudeHtml"])
        self.assertEqual(res["apiCalls"][3]["body"]["executor_type"], "claude_code")
        self.assertEqual(res["apiCalls"][3]["body"]["model_hint"], "claude-opus-5-5")

        self.assertNotIn('value="ultra"', res["claudeHtml"])
        self.assertIn('<option value="ultra" selected disabled>ultra</option>', res["legacyHtml"])
        self.assertIn("不接受 ultra，现在按 CLI 的默认强度运行", res["legacyHtml"])
        self.assertEqual(res["savedEffort"], "ultra")
        self.assertEqual(res["apiCalls"][4]["body"]["model_hint"], "opus")
        self.assertEqual(res["syncToast"]["kind"], "success")
        self.assertIn("强度=默认", res["syncToast"]["message"])
        self.assertTrue(res["warningHidden"])
        self.assertEqual(res["apiCalls"][5]["body"]["reasoning_effort"], "max")

    def test_acp_model_dropdown_shows_probed_models_default_refresh_and_failure_reason(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "prompt-editor.js", "inspector-agent.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const els = {{}};
function makeEl(id = "") {{
  const listeners = {{}};
  return {{
    id, value: "", textContent: "", _html: "", disabled: false, dataset: {{}}, style: {{}},
    classList: {{ add() {{}}, remove() {{}}, contains() {{ return false; }}, toggle() {{}} }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    async dispatch(t) {{ for (const fn of listeners[t] || []) await fn({{ target: this, currentTarget: this }}); }},
    focus() {{}}, querySelector() {{ return null; }}, querySelectorAll() {{ return []; }},
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{
      this._html = String(v);
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) els[m[1]] = makeEl(m[1]);
    }},
  }};
}}
const apiCalls = [];
const ctx = {{
  els, makeEl, renders: 0,
  document: {{ getElementById: (id) => (els[id] ||= makeEl(id)), addEventListener: () => {{}} }},
  fetch: async (url, opts = {{}}) => {{
    apiCalls.push({{ url: String(url), method: (opts.method || "GET").toUpperCase() }});
    return {{ ok: true, status: 200, json: async () => ({{
      available_models: ["opencode/big-pickle"], default_model: "", models_detail: "Not logged in",
    }}) }};
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshNodeHubData: async () => {{}}, renderCanvas: () => {{}}, renderAll: () => {{}},
  bindTextInput: () => {{}}, topologyDeliveryText: () => "", renderAgentAccountHtml: () => "",
  getEffectiveAgentStatus: () => ({{ state: "IDLE" }}),
  getCanvasAgentRoleInfo: () => ({{ isBrain: false, isWorker: true }}),
  getCanvasAgentsOnActive: () => [], getCanvasRuns: () => [], renderInspectorSummaryCardHtml: () => "",
  renderBrainSessionPill: () => "", renderDiagnosticResultCard: () => "", isPresetAgentPrompt: () => true,
  defaultAgentPrompt: () => "", followPresetPrompt: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext("saveNow = async () => {{}}; scheduleSave = () => {{}}; showToast = () => {{}}; renderInspector = () => {{ renders++; draw(); }};", ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    const agent = {{
      id: "oc-1", kind: "agent", name: "OpenCode", provider: {{ type: "acp", model_hint: "" }},
      connector: {{ type: "local", endpoint: "node-1://oc-1" }}, visibility_depth: "2", base_prompt: "",
    }};
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "oc-1", kind: "agent" }}], edges: [] }}],
      inventory: {{ agents: [agent], projects: [], envs: [] }},
    }};
    appState.live.workers = [{{
      agent_id: "oc-1", node_id: "node-1", executor_type: "acp", health: "READY",
      available_models: ["opencode/big-pickle", "opencode/flint"], models_exhaustive: false,
      default_model: "opencode/big-pickle",
    }}];
    appState.nodeHub.nodes = [{{ node_id: "node-1", configured_executors: [], executors: [] }}];
    const titleEl = makeEl("inspector-title"), bodyEl = makeEl("inspector-body");
    globalThis.draw = () => renderAgentInspector(titleEl, bodyEl, agent, appState.data.canvases[0].cards[0], appState.data.canvases[0]);
    draw();
    const probedHtml = bodyEl.innerHTML;
    await els["btn-refresh-models"].dispatch("click");
    const failedHtml = bodyEl.innerHTML, worker = appState.live.workers[0], shown = {{}};
    const show = (name, model, effort, live) => {{
      Object.assign(worker, {{ effort_levels: undefined }}, live);
      agent.provider = {{ type: "acp", model_hint: model, reasoning_effort: effort }};
      draw();
      shown[name] = bodyEl.innerHTML;
    }};
    show("levels", "glm", "high", {{ model_hint: "glm", effort_levels: ["none", "high"] }});
    show("reread", "glm", "high", {{ model_hint: "glm" }});
    show("notOffered", "glm", "medium", {{ model_hint: "glm", effort_levels: ["none", "high"] }});
    show("otherModel", "flint", "high", {{ model_hint: "glm", effort_levels: ["none", "high"] }});
    show("noLevels", "flint", "high", {{ model_hint: "flint", effort_levels: [] }});
    return {{ probedHtml, failedHtml, renders, shown }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, apiCalls }}));
}})();
"""
        res = _run_node(script)
        probed = res["probedHtml"]
        self.assertIn("还没读到这个模型的强度档位", probed)
        self.assertNotIn('<select id="inp-reasoning-effort"', probed)
        self.assertIn('<option value="" selected>默认（opencode/big-pickle）</option>', probed)
        self.assertIn('<option value="opencode/flint"', probed)
        self.assertIn('id="btn-refresh-models"', probed)
        self.assertNotIn('id="models-detail"', probed)
        self.assertEqual(res["apiCalls"], [{"url": "/api/live/agents/oc-1/refresh-models", "method": "POST"}])
        self.assertEqual(res["renders"], 1)
        failed = res["failedHtml"]
        self.assertIn('id="models-detail"', failed)
        self.assertIn("读不到模型列表：Not logged in", failed)
        self.assertIn('<option value="" selected>默认（由 CLI 决定）</option>', failed)
        self.assertIn('value="__custom__"', failed)  # manual entry stays possible

        # The levels are the chosen model's own, and stay while the Worker reads them again after a change.
        shown = res["shown"]
        for name in ("levels", "reread"):
            self.assertIn('<option value="none" >none</option>', shown[name])
            self.assertIn('<option value="high" selected>', shown[name])
            self.assertNotIn('<option value="medium"', shown[name])
            self.assertNotIn('id="acp-effort-note"', shown[name])
        self.assertIn("这个模型没有 medium，现在用默认强度", shown["notOffered"])
        self.assertIn('<option value="" selected>', shown["notOffered"].split('id="inp-reasoning-effort"')[1])
        self.assertIn("还没读到这个模型的强度档位", shown["otherModel"])
        self.assertIn("这个模型没有强度设置", shown["noLevels"])
        self.assertNotIn('<select id="inp-reasoning-effort"', shown["noLevels"])

    def test_infra_callers_pass_full_node_object_to_add_live_executor(self) -> None:
        infra_src = (JS_DIR / "infra.js").read_text(encoding="utf-8")
        insp_infra_src = (JS_DIR / "inspector-infra.js").read_text(encoding="utf-8")
        self.assertIn("addLiveExecutorToCanvas(ex, nh || { node_id: nid }", infra_src)
        self.assertIn("addLiveExecutorToCanvas(exPayload, nh || { node_id: nid }", insp_infra_src)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class B77StageAwareProgressBannerTests(unittest.TestCase):
    def test_verifying_and_preparing_show_elapsed_and_never_warn_stalled_zh_and_en(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "task-status.js", "task-drawer.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set();
  return {{
    id, innerHTML: "", dataset: {{}},
    classList: {{ toggle() {{}}, add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }} }},
    addEventListener() {{}}, querySelector() {{ return null; }}, querySelectorAll() {{ return []; }},
  }};
}}
const els = {{}};
const ctx = {{
  els,
  document: {{ activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)), addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext("saveNow = async () => {{}}; showToast = () => {{}};", ctx);

const out = vm.runInContext(`(() => {{
  const now = new Date(2026, 11, 9, 14, 0, 0);
  const threeMinAgo = new Date(now.getTime() - 3 * 60 * 1000).toISOString();
  const twelveMinAgo = new Date(now.getTime() - 12 * 60 * 1000).toISOString();

  function evalAll(lang) {{
    setLang(lang, {{ persist: false, rerender: false }});
    return {{
      preparingWithAgent: taskStatusLine(
        {{ status: "RUNNING", stage: "PREPARING_WORKTREE", target_agent: "win-codex", progress: {{ started_at: threeMinAgo, idle_sec: 900, stalled: true }} }},
        {{ now }}
      ),
      preparingNoAgent: taskStatusLine(
        {{ status: "RUNNING", stage: "PREPARING_WORKTREE", started_at: threeMinAgo }},
        {{ now }}
      ),
      verifyingLongAndSilent: taskStatusLine(
        {{ status: "RUNNING", stage: "VERIFYING", target_agent: "win-codex", progress: {{ started_at: twelveMinAgo, idle_sec: 900, stalled: true }} }},
        {{ now }}
      ),
      codingStalled: taskStatusLine(
        {{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-codex", progress: {{ started_at: twelveMinAgo, idle_sec: 720, stalled: true }} }},
        {{ now }}
      ),
    }};
  }}

  const zh = evalAll("zh");
  const en = evalAll("en");

  // Also check task-drawer banner rendering in VERIFYING vs EXECUTING_AGENT (stalled)
  setLang("zh", {{ persist: false, rerender: false }});
  appState.data = {{ active_canvas_id: "c1", canvases: [{{ id: "c1", cards: [], edges: [] }}], inventory: {{ agents: [], projects: [], envs: [] }} }};
  const nowReal = new Date();
  const realTwelveMinAgo = new Date(nowReal.getTime() - 12 * 60 * 1000).toISOString();
  appState.live.mappedRuns = normalizeBrokerRuns({{
    project_id: "p1",
    runs: [{{
      run_id: "r1", title: "Run 1", status: "ACTIVE",
      tasks: [
        {{ task_id: "t-ver", title: "全量验收", status: "RUNNING", stage: "VERIFYING", target_agent: "win-codex", progress: {{ started_at: realTwelveMinAgo, idle_sec: 720, stalled: true }} }},
        {{ task_id: "t-prep", title: "准备工作区任务", status: "RUNNING", stage: "PREPARING_WORKTREE", target_agent: "win-codex", progress: {{ started_at: realTwelveMinAgo, idle_sec: 720, stalled: true }} }},
      ],
    }}],
  }});
  globalThis.findRunAndTask = (rid, tid) => {{
    const run = appState.live.mappedRuns.find((r) => r.id === rid);
    return {{ run, task: run?.tasks?.find((t) => t.id === tid) || null }};
  }};
  appState.live.selectedTaskDetail = {{
    taskId: "t-ver", fp: "fp-ver",
    data: {{ task: {{ task_id: "t-ver", project_id: "p1", status: "RUNNING", stage: "VERIFYING", target_agent: "win-codex", progress: {{ started_at: realTwelveMinAgo, idle_sec: 720, stalled: true }} }}, attempts: [], events: [], logs: [], artifacts: [] }},
  }};
  openTaskDrawer("r1", "t-ver");
  const verifyingDrawerHtml = els["task-drawer-content"].innerHTML;

  appState.live.selectedTaskDetail = {{
    taskId: "t-prep", fp: "fp-prep",
    data: {{ task: {{ task_id: "t-prep", project_id: "p1", status: "RUNNING", stage: "PREPARING_WORKTREE", target_agent: "win-codex", progress: {{ started_at: realTwelveMinAgo, idle_sec: 720, stalled: true }} }}, attempts: [], events: [], logs: [], artifacts: [] }},
  }};
  openTaskDrawer("r1", "t-prep");
  const preparingDrawerHtml = els["task-drawer-content"].innerHTML;

  return {{ zh, en, verifyingDrawerHtml, preparingDrawerHtml }};
}})()`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)

        # zh checks
        self.assertEqual(
            res["zh"]["preparingWithAgent"],
            {"phase": "干活", "text": "win-codex 在准备工作区 · 已 3 分钟", "tone": "neutral"},
        )
        self.assertEqual(
            res["zh"]["preparingNoAgent"],
            {"phase": "干活", "text": "正在准备工作区 · 已 3 分钟", "tone": "neutral"},
        )
        self.assertEqual(
            res["zh"]["verifyingLongAndSilent"],
            {"phase": "跑测试", "text": "在跑验收命令 · 已 12 分钟", "tone": "neutral"},
        )
        self.assertEqual(res["zh"]["codingStalled"]["tone"], "signal")
        self.assertIn("可能卡住", res["zh"]["codingStalled"]["text"])

        # en checks
        self.assertEqual(
            res["en"]["preparingWithAgent"],
            {"phase": "Work", "text": "win-codex preparing worktree · 3m elapsed", "tone": "neutral"},
        )
        self.assertEqual(
            res["en"]["preparingNoAgent"],
            {"phase": "Work", "text": "Preparing worktree · 3m elapsed", "tone": "neutral"},
        )
        self.assertEqual(
            res["en"]["verifyingLongAndSilent"],
            {"phase": "Verify", "text": "Running verification · 12m elapsed", "tone": "neutral"},
        )
        self.assertEqual(res["en"]["codingStalled"]["tone"], "signal")
        self.assertIn("may be stalled", res["en"]["codingStalled"]["text"])

        # Drawer banner checks
        self.assertIn("task-drawer-banner tone-neutral", res["verifyingDrawerHtml"])
        self.assertIn("在跑验收命令 · 已 12 分钟", res["verifyingDrawerHtml"])
        self.assertNotIn("可能卡住", res["verifyingDrawerHtml"])

        self.assertIn("task-drawer-banner tone-neutral", res["preparingDrawerHtml"])
        self.assertIn("win-codex 在准备工作区 · 已 12 分钟", res["preparingDrawerHtml"])
        self.assertNotIn("可能卡住", res["preparingDrawerHtml"])


if __name__ == "__main__":
    unittest.main()
