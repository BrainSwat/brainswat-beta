"""Tests for B45 (mock provider), U32 (env card defaults), U34 (Brain quota copy), and U29 (discovered CLI enabled tag)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import ma_studio

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS_DIR = STUDIO_STATIC / "js"
I18N_JS = JS_DIR / "i18n.js"
CORE_JS = JS_DIR / "core.js"
LIVE_JS = JS_DIR / "live.js"
CARDS_JS = JS_DIR / "cards.js"
CANVAS_JS = JS_DIR / "canvas.js"
INSPECTOR_AGENT_JS = JS_DIR / "inspector-agent.js"
INSPECTOR_CARDS_JS = JS_DIR / "inspector-cards.js"
NODE_HUB_JS = JS_DIR / "node-hub.js"

CLAUDE_EMPTY_LABEL = "Claude 跑过任务后显示额度"
CLAUDE_EMPTY_HINT = "Claude 的额度只能从它执行任务时的官方输出读到，交互会话里用掉的额度这里看不到"
BRAIN_EMPTY_LABEL = "托管 Brain 跑过一轮后显示额度"
BRAIN_EMPTY_HINT = (
    "托管 Brain 每跑一轮都会从 Claude 的官方输出读到额度；"
    "在交互或后台会话里用掉的额度这里读不到，可在 Claude Code 里用 /usage 查看"
)


def _find_modern_node() -> str | None:
    candidates: list[str] = []
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    try:
        import playwright  # type: ignore[import-not-found]

        driver_dir = Path(playwright.__file__).resolve().parent / "driver"
        bundled = driver_dir / ("node.exe" if sys.platform == "win32" else "node")
        if bundled.exists():
            candidates.append(str(bundled))
    except Exception:
        pass

    for path in candidates:
        try:
            proc = subprocess.run([path, "-v"], capture_output=True, text=True, check=False, timeout=5)
            m = re.match(r"v(\d+)\.", (proc.stdout or "").strip())
            if proc.returncode == 0 and m and int(m.group(1)) >= 16:
                return path
        except Exception:
            continue
    return None


NODE_BIN = _find_modern_node()


def _run_node_script(script: str) -> dict:
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class MockProviderUiTests(unittest.TestCase):
    """B45: mock provider in options, inspector fallback, inventory meta, and addLiveExecutorToCanvas."""

    def test_provider_options_and_add_live_executor_mock(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const ctx = {{
  document: {{
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  placeCardOnCanvas: () => {{}},
  saveNow: async () => {{}},
  renderAll: () => {{}},
  renderNodeHubModal: () => {{}},
  closeNodeHub: () => {{}},
  showToast: () => {{}},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);

vm.runInContext(`
  saveNow = async () => {{}};
  showToast = () => {{}};
  globalThis.__run = async () => {{
    appState.data = {{
      active_canvas_id: "c1",
      inventory: {{ agents: [], projects: [], envs: [] }},
      canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
    }};
    await addLiveExecutorToCanvas(
      {{ agent_id: "mock-1", name: "Mock Runner", executor_type: "mock", binary: "mock" }},
      {{ node_id: "local-node", network_mode: "local" }},
      {{ closeModal: false }}
    );
    const added = appState.data.inventory.agents.find((a) => a.id === "mock-1");
    return {{
      hasMockOption: PROVIDER_OPTIONS.includes("mock"),
      inferredMock: inferProviderTypeFromExecutor({{ executor_type: "mock", agent_id: "m1" }}),
      addedProviderType: added?.provider?.type,
    }};
  }};
`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
        res = _run_node_script(script)
        self.assertTrue(res["hasMockOption"])
        self.assertEqual(res["inferredMock"], "mock")
        self.assertEqual(res["addedProviderType"], "mock")

    def test_agent_inspector_selects_mock_and_unknown_provider_and_inventory_meta(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const elements = new Map();
function makeEl(id) {{
  if (!elements.has(id)) {{
    elements.set(id, {{
      id,
      innerHTML: "",
      textContent: "",
      value: "",
      dataset: {{}},
      classList: {{ add: () => {{}}, remove: () => {{}}, contains: () => false }},
      addEventListener: () => {{}},
      querySelector: () => null,
      querySelectorAll: () => [],
    }});
  }}
  return elements.get(id);
}}

const ctx = {{
  document: {{
    getElementById: (id) => makeEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  bindTextInput: () => {{}},
  scheduleSave: () => {{}},
  renderCanvas: () => {{}},
  renderInspector: () => {{}},
  renderAll: () => {{}},
  topologyDeliveryText: () => "worktree",
  renderBrainSessionPill: () => "",
  showToast: () => {{}},
  setInterval: () => 0,
  clearInterval: () => {{}},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CANVAS_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(JS_DIR / "prompt-editor.js"))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(INSPECTOR_AGENT_JS))}, "utf8"), ctx);

vm.runInContext(`
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{
      agents: [
        {{
          id: "mock-legacy",
          kind: "agent",
          name: "Mock Legacy",
          provider: {{ type: "custom_cli", model_hint: "" }},
          connector: {{ type: "local", endpoint: "local://mock-legacy" }},
          visibility_depth: "2",
        }},
        {{
          id: "future-agent",
          kind: "agent",
          name: "Future Agent",
          provider: {{ type: "custom_cli", model_hint: "" }},
          connector: {{ type: "local", endpoint: "local://future-agent" }},
          visibility_depth: "2",
        }},
      ],
      projects: [],
      envs: [],
    }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  appState.live.workers = [
    {{ agent_id: "mock-legacy", node_id: "n1", executor_type: "mock", health: "READY" }},
    {{ agent_id: "future-agent", node_id: "n1", executor_type: "future_cli", health: "READY" }},
  ];

  const titleEl = {{ textContent: "" }};
  const bodyEl = {{ innerHTML: "" }};
  const canvas = getActiveCanvas();

  renderAgentInspector(titleEl, bodyEl, appState.data.inventory.agents[0], {{ entity_id: "mock-legacy" }}, canvas);
  const mockInspectorHtml = document.getElementById("agent-inspector-content").innerHTML;

  renderAgentInspector(titleEl, bodyEl, appState.data.inventory.agents[1], {{ entity_id: "future-agent" }}, canvas);
  const futureInspectorHtml = document.getElementById("agent-inspector-content").innerHTML;

  const mockProvider = resolveAgentProviderType(appState.data.inventory.agents[0]);
  const futureProvider = resolveAgentProviderType(appState.data.inventory.agents[1]);

  globalThis.__out = {{ mockInspectorHtml, futureInspectorHtml, mockProvider, futureProvider }};
`, ctx);
process.stdout.write(JSON.stringify(ctx.__out));
"""
        res = _run_node_script(script)
        self.assertIn('<option value="mock" selected>mock</option>', res["mockInspectorHtml"])
        self.assertNotIn('<option value="claude_code" selected>', res["mockInspectorHtml"])

        self.assertIn('<option value="future_cli" selected>future_cli</option>', res["futureInspectorHtml"])
        self.assertNotIn('<option value="claude_code" selected>', res["futureInspectorHtml"])

        self.assertEqual(res["mockProvider"], "mock")
        self.assertEqual(res["futureProvider"], "future_cli")


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class EnvCardDefaultsUiTests(unittest.TestCase):
    """U32: new env card defaults to local with empty host/credential_ref and example placeholders."""

    def test_new_env_card_defaults_and_inspector_placeholders(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const elements = new Map();
function makeEl(id) {{
  if (!elements.has(id)) {{
    elements.set(id, {{
      id,
      innerHTML: "",
      textContent: "",
      value: "",
      dataset: {{}},
      addEventListener: () => {{}},
    }});
  }}
  return elements.get(id);
}}

const ctx = {{
  document: {{
    getElementById: (id) => makeEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  placeCardOnCanvas: () => {{}},
  scheduleSave: () => {{}},
  renderAll: () => {{}},
  renderCanvas: () => {{}},
  renderInspector: () => {{}},
  showToast: () => {{}},
  bindTextInput: () => {{}},
  clearTimeout: () => {{}},
  setTimeout: () => 0,
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(JS_DIR / "prompt-editor.js"))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(INSPECTOR_CARDS_JS))}, "utf8"), ctx);

vm.runInContext(`
  showToast = () => {{}};
  scheduleSave = () => {{}};
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{ agents: [], projects: [], envs: [] }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  addNewCard("env");
  addNewCard("env", {{ envType: "ssh", workerNodeId: "" }});
  const defaultEnv = appState.data.inventory.envs[0];
  const sshEnv = appState.data.inventory.envs[1];

  const titleEl = {{ textContent: "" }};
  const bodyEl = {{ innerHTML: "" }};
  const setters = {{}};
  bindTextInput = (id, setter) => {{ setters[id] = setter; }};
  renderEnvInspector(titleEl, bodyEl, defaultEnv, {{ entity_id: defaultEnv.id }}, getActiveCanvas());
  globalThis.__out = {{
    defaultEnv: {{ ...defaultEnv }},
    sshEnv,
    inspectorHtml: bodyEl.innerHTML,
    workDirLabels: I18N_EXTRA_PAIRS["inspCard.envWorkDirLabel"],
  }};
  document.getElementById = () => null;
  setters["inp-env-workdir"](" /srv/work ");
  setters["inp-env-max-files"]("50");
  setters["inp-env-max-mb"]("");
  const {{ work_dir, transfer_max_files, transfer_max_mb }} = defaultEnv;
  globalThis.__out.edited = {{ work_dir, transfer_max_files, transfer_max_mb }};
`, ctx);
process.stdout.write(JSON.stringify(ctx.__out));
"""
        res = _run_node_script(script)
        default_env = res["defaultEnv"]
        self.assertEqual(default_env["env_type"], "local")
        self.assertEqual(default_env["host"], "")
        self.assertEqual(default_env["credential_ref"], "")
        self.assertEqual(default_env["worker_node_id"], "")

        ssh_env = res["sshEnv"]
        self.assertEqual(ssh_env["env_type"], "ssh")
        self.assertEqual(ssh_env["host"], "")
        self.assertEqual(ssh_env["credential_ref"], "")

        html = res["inspectorHtml"]
        self.assertIn('id="inp-env-host"', html)
        self.assertIn('placeholder="例：10.0.0.10"', html)
        self.assertIn('id="inp-env-cred"', html)
        self.assertIn('placeholder="例：ssh-agent 或 env:VAR"', html)
        self.assertNotIn('value="10.0.0.10"', html)

        # F62: the work directory and the transfer limits are edited on the card and stored on the entity.
        self.assertEqual(default_env["work_dir"], "")
        self.assertIn('id="inp-env-workdir"', html)
        self.assertEqual(res["edited"], {"work_dir": "/srv/work", "transfer_max_files": 50, "transfer_max_mb": None})
        self.assertIn("工作目录", res["workDirLabels"][0])
        self.assertIn("Work directory", res["workDirLabels"][1])
        self.assertNotIn('value="ssh-agent"', html)
        self.assertIn('<option value="" selected>Broker 本机直连 (broker-local)</option>', html)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class BrainClaudeEmptyQuotaUiTests(unittest.TestCase):
    """U34: Brain-role Claude empty quota copy differs from executor-role Claude."""

    def test_brain_vs_executor_claude_and_other_executors(self) -> None:
        now_iso = "2026-12-06T12:00:00Z"
        script = f"""
const fs = require("fs");
const vm = require("vm");

const ctx = {{
  document: {{
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  window: {{ innerWidth: 1280, innerHeight: 800 }},
  CSS: {{ escape: (s) => String(s) }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  clearTimeout: () => {{}},
  setTimeout: () => 0,
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CARDS_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(INSPECTOR_AGENT_JS))}, "utf8"), ctx);

vm.runInContext(`
  appState.live.connected = true;
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{
      agents: [
        {{ id: "claude-brain", kind: "agent", role: "brain", provider: {{ type: "claude_code" }} }},
        {{ id: "claude-worker", kind: "agent", role: "worker", provider: {{ type: "claude_code" }} }},
        {{ id: "codex-worker", kind: "agent", role: "worker", provider: {{ type: "codex" }} }},
        {{ id: "claude-brain-with-data", kind: "agent", role: "brain", provider: {{ type: "claude_code" }} }},
      ],
      projects: [],
      envs: [],
    }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  appState.live.workers = [
    {{
      agent_id: "claude-brain",
      executor_type: "claude_code",
      account: {{ auth_mode: "subscription", windows: [], checked_at: {json.dumps(now_iso)} }},
    }},
    {{
      agent_id: "claude-worker",
      executor_type: "claude_code",
      account: {{ auth_mode: "subscription", windows: [], checked_at: {json.dumps(now_iso)} }},
    }},
    {{
      agent_id: "codex-worker",
      executor_type: "codex",
      account: {{ auth_mode: "subscription", windows: [], checked_at: {json.dumps(now_iso)} }},
    }},
    {{
      agent_id: "claude-brain-with-data",
      executor_type: "claude_code",
      account: {{
        auth_mode: "subscription",
        checked_at: {json.dumps(now_iso)},
        windows: [{{ name: "5h", remaining_percent: 80, resets_at: "2099-01-01T00:00:00Z" }}],
      }},
    }},
  ];

  globalThis.__out = {{}};
  for (const id of ["claude-brain", "claude-worker", "codex-worker", "claude-brain-with-data"]) {{
    globalThis.__out[id] = {{
      badge: _renderAgentQuotaBarHtml(id),
      ring: renderAgentQuotaRingHtml(id),
      popover: renderAccountPopoverContent(id),
    }};
  }}
`, ctx);
process.stdout.write(JSON.stringify(ctx.__out));
"""
        res = _run_node_script(script)

        brain = res["claude-brain"]
        self.assertIn(BRAIN_EMPTY_LABEL, brain["badge"])
        self.assertNotIn(CLAUDE_EMPTY_LABEL, brain["badge"])
        self.assertIn(BRAIN_EMPTY_HINT, brain["popover"])

        worker = res["claude-worker"]
        self.assertIn(CLAUDE_EMPTY_LABEL, worker["badge"])
        self.assertNotIn(BRAIN_EMPTY_LABEL, worker["badge"])
        self.assertIn(CLAUDE_EMPTY_HINT, worker["popover"])

        codex = res["codex-worker"]
        self.assertIn("剩余额度未知", codex["badge"])
        self.assertIn("暂无配额窗口数据", codex["popover"])

        brain_data = res["claude-brain-with-data"]
        self.assertIn("剩余 80%", brain_data["badge"])
        # A ring only for a number the CLI reported: none of the three without one draws an empty ring.
        self.assertEqual([res[key]["ring"] for key in ("claude-brain", "claude-worker", "codex-worker")], [""] * 3)
        self.assertIn('<span class="quota-ring-val" aria-hidden="true">80</span>', brain_data["ring"])
        self.assertNotIn(BRAIN_EMPTY_LABEL, brain_data["badge"])


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class DiscoveredCliEnabledUiTests(unittest.TestCase):
    """U29: discovered CLI list shows non-clickable '已启用' tag for matching executor_type + agent_id."""

    def test_enabled_tag_and_different_agent_id_can_enable(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

let capturedHtml = "";
const inputHandlers = new Map();
const slotHtml = new Map();

const bodyEl = {{
  dataset: {{}},
  addEventListener: () => {{}},
  set innerHTML(v) {{
    capturedHtml = v;
  }},
  get innerHTML() {{
    return capturedHtml;
  }},
  querySelectorAll: (sel) => {{
    if (sel === "[data-tool-wid]") {{
      return [0, 1, 2].map((idx) => ({{
        dataset: {{ toolWid: String(idx) }},
        value: "",
        addEventListener: (ev, fn) => {{
          if (ev === "input") inputHandlers.set(idx, {{ fn, inp: null }});
        }},
      }})).map((obj, idx) => {{
        const origAdd = obj.addEventListener;
        obj.addEventListener = (ev, fn) => {{
          if (ev === "input") inputHandlers.set(idx, {{ fn, inp: obj }});
        }};
        return obj;
      }});
    }}
    return [];
  }},
  querySelector: (sel) => {{
    const m = sel.match(/\\[data-tool-action="(\\d+)"\\]/);
    if (m) {{
      const idx = Number(m[1]);
      return {{
        set innerHTML(v) {{ slotHtml.set(idx, v); }},
        get innerHTML() {{ return slotHtml.get(idx) || ""; }},
        querySelector: () => null,
      }};
    }}
    return null;
  }},
}};

const elements = new Map([
  ["node-hub-body", bodyEl],
  ["nh-sel-node", {{ addEventListener: () => {{}} }}],
  ["nh-custom-cli", {{ addEventListener: () => {{}} }}],
  ["btn-nh-save-ex", {{ addEventListener: () => {{}} }}],
]);

const ctx = {{
  document: {{
    getElementById: (id) => elements.get(id) || {{ addEventListener: () => {{}}, classList: {{ toggle: () => {{}} }} }},
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  isWorkerPlacedOnCanvas: () => false,
  showToast: () => {{}},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(NODE_HUB_JS))}, "utf8"), ctx);

vm.runInContext(`
  appState.nodeHub.tab = "executors";
  appState.nodeHub.selectedNodeId = "node-1";
  appState.nodeHub.nodes = [{{
    node_id: "node-1",
    host_os: "linux",
    node_status: "ONLINE",
    network_mode: "local",
    discovered_tools: [
      {{ name: "Claude Code", executor_type: "claude_code", recommended_agent_id: "claude-native", available: true }},
      {{ name: "Codex CLI", executor_type: "codex", recommended_agent_id: "codex-2", available: true }},
      {{ name: "AGY CLI", executor_type: "agy", recommended_agent_id: "agy-1", available: true }},
    ],
    configured_executors: [
      {{ agent_id: "claude-native", executor_type: "claude_code" }},
      {{ agent_id: "codex-1", executor_type: "codex" }},
    ],
    executors: [
      {{ agent_id: "claude-native", executor_type: "claude_code", health: "READY" }},
      {{ agent_id: "codex-1", executor_type: "codex", health: "READY" }},
    ],
  }}];
  renderNodeHubModal();
`, ctx);

// Simulate typing a different agent_id for tool 0 (claude-native -> claude-2)
const h0 = inputHandlers.get(0);
h0.inp.value = "claude-2";
h0.fn();
const afterChangeToNewId = slotHtml.get(0);

// Simulate typing back the already-enabled agent_id (claude-native)
h0.inp.value = "claude-native";
h0.fn();
const afterChangeBack = slotHtml.get(0);

process.stdout.write(JSON.stringify({{
  initialHtml: capturedHtml,
  afterChangeToNewId,
  afterChangeBack,
}}));
"""
        res = _run_node_script(script)
        html = res["initialHtml"]

        # Tool 0 (claude_code + claude-native) is already enabled -> non-clickable 已启用 span, no button
        self.assertIn('data-tool-enabled="0"', html)
        self.assertIn(">已启用</span>", html)
        self.assertNotIn('data-enable-tool="0"', html)

        # Tool 1 (codex + codex-2) has different agent_id from codex-1 -> still has clickable + 启用 button
        self.assertIn('data-enable-tool="1"', html)
        self.assertNotIn('data-tool-enabled="1"', html)

        # Tool 2 (agy + agy-1) is not enabled -> still has clickable + 启用 button
        self.assertIn('data-enable-tool="2"', html)

        # Changing input to a different agent_id restores clickable + 启用 button
        self.assertIn('data-enable-tool="0"', res["afterChangeToNewId"])
        self.assertIn("+ 启用</button>", res["afterChangeToNewId"])

        # Changing input back to already-enabled agent_id restores non-clickable 已启用 tag
        self.assertIn('data-tool-enabled="0"', res["afterChangeBack"])
        self.assertIn(">已启用</span>", res["afterChangeBack"])


if __name__ == "__main__":
    unittest.main()
