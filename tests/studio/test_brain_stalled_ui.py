"""Tests for B65 frontend: brain_stalled inbox items, wake button & 409 toast, and Brain card stalled status."""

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
class BrainStalledUiTests(unittest.TestCase):
    def test_brain_stalled_idle_and_quota_wording_zh_and_en(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const out = vm.runInContext(`
  const now = new Date(2026, 11, 7, 10, 30, 0);
  const fifteenMinAgo = new Date(now.getTime() - 15 * 60 * 1000).toISOString();
  const resetIso = new Date(2026, 11, 7, 14, 30, 0).toISOString();

  const idleItem = {{
    kind: "brain_stalled", run_id: "r1", brain_id: "brain-1", reason: "idle",
    resume_at: null, last_await_at: fifteenMinAgo,
    action: {{ kind: "wake_brain", brain_id: "brain-1" }},
    actions: [{{ id: "wake_brain", method: "POST", path: "/api/live/brains/brain-1/wake" }}],
  }};
  const quotaItem = {{
    kind: "brain_stalled", run_id: "r1", brain_id: "brain-1", reason: "quota",
    resume_at: resetIso, last_await_at: fifteenMinAgo,
    action: {{ kind: "wake_brain", brain_id: "brain-1" }},
  }};
  const missingFields = {{
    kind: "brain_stalled", brain_id: "brain-1", reason: "idle", resume_at: null, last_await_at: null,
  }};

  setLang("zh", {{ persist: false }});
  const zh = {{
    idle: formatInboxItem(idleItem, {{ now }}),
    quota: formatInboxItem(quotaItem, {{ now }}),
    missing: formatInboxItem(missingFields, {{ now }}),
  }};

  setLang("en", {{ persist: false }});
  const en = {{
    idle: formatInboxItem(idleItem, {{ now }}),
    quota: formatInboxItem(quotaItem, {{ now }}),
    missing: formatInboxItem(missingFields, {{ now }}),
  }};

  ({{ zh, en }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)

        # zh
        self.assertEqual(res["zh"]["idle"]["title"], "Brain brain-1 停下了：15 分钟没有处理事件")
        self.assertEqual([a["label"] for a in res["zh"]["idle"]["actions"]], ["叫醒 Brain"])
        self.assertEqual(res["zh"]["quota"]["title"], "Brain brain-1 额度用完，约 14:30 恢复")
        # Synthesized from `action` even when `actions` array is omitted
        self.assertEqual([a["label"] for a in res["zh"]["quota"]["actions"]], ["叫醒 Brain"])
        self.assertEqual(res["zh"]["quota"]["actions"][0]["path"], "/api/live/brains/brain-1/wake")
        self.assertEqual(res["zh"]["missing"]["title"], "Brain brain-1 停下了")

        # en
        self.assertEqual(res["en"]["idle"]["title"], "Brain brain-1 stalled: no events processed for 15 min")
        self.assertEqual([a["label"] for a in res["en"]["idle"]["actions"]], ["Wake Brain"])
        self.assertEqual(res["en"]["quota"]["title"], "Brain brain-1 quota exhausted, resets around 14:30")
        self.assertEqual([a["label"] for a in res["en"]["quota"]["actions"]], ["Wake Brain"])
        self.assertEqual(res["en"]["missing"]["title"], "Brain brain-1 stalled")

    def test_wake_brain_button_disables_while_pending_and_handles_success_and_409(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeButton(attrs) {{
  const listeners = {{}};
  return {{
    disabled: false,
    dataset: {{ ...attrs }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    async click() {{
      for (const fn of listeners.click || []) await fn();
    }},
  }};
}}
function makeEl(id = "") {{
  let html = "";
  let wakeBtns = [];
  return {{
    id, textContent: "", title: "", disabled: false, dataset: {{}},
    classList: {{ toggle() {{}}, add() {{}}, remove() {{}}, contains() {{ return false; }} }},
    setAttribute() {{}}, getAttribute() {{ return null; }},
    addEventListener() {{}}, appendChild() {{}}, remove() {{}},
    get innerHTML() {{ return html; }},
    set innerHTML(v) {{
      html = String(v);
      wakeBtns = [];
      const re = /data-inbox-item="(\\d+)"\\s+data-inbox-action="(\\d+)"\\s+data-action-id="([^"]+)"/g;
      let m;
      while ((m = re.exec(html)) !== null) {{
        wakeBtns.push(makeButton({{ inboxItem: m[1], inboxAction: m[2], actionId: m[3] }}));
      }}
    }},
    querySelectorAll(sel) {{
      if (sel === "[data-inbox-item][data-inbox-action]") return wakeBtns;
      return [];
    }},
    get _buttons() {{ return wakeBtns; }},
  }};
}}
const els = {{}}, fetchCalls = [], toasts = [];
let nextResponse = null;
let pendingResolve = null;
let refreshCount = 0;

const ctx = {{
  els,
  toasts,
  document: {{
    getElementById: (id) => (els[id] ||= makeEl(id)),
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {{}},
  }},
  fetch: (url, opts = {{}}) => {{
    fetchCalls.push({{ method: (opts.method || "GET").toUpperCase(), url: String(url) }});
    return new Promise((resolve) => {{
      const resp = nextResponse;
      if (resp && resp.defer) {{
        pendingResolve = () => resolve(resp.value);
      }} else {{
        resolve(resp.value);
      }}
    }});
  }},
  bumpRefresh: () => {{ refreshCount += 1; }},
  renderInspector: () => {{}},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams, Promise,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    showToast = (msg, kind) => {{ toasts.push({{ msg, kind }}); }};
    refreshLiveSnapshot = async () => {{ bumpRefresh(); }};
    appState.live.connected = true;
    appState.live.projectId = "p1";
    appState.live.projectRegistered = true;
    appState.live.inbox = {{
      projectId: "p1", total: 1, loaded: true, error: null,
      items: [{{
        kind: "brain_stalled", run_id: "r1", brain_id: "brain-1", reason: "idle",
        resume_at: null, last_await_at: new Date(Date.now() - 12 * 60000).toISOString(),
        action: {{ kind: "wake_brain", brain_id: "brain-1" }},
        actions: [{{ id: "wake_brain", method: "POST", path: "/api/live/brains/brain-1/wake" }}],
      }}],
    }};
    renderInboxPane();
    return els["run-inbox-body"]._buttons[0];
  }})()`, ctx);
  const btn = res;

  // 1) Pending state disables button; 200 shows success toast and refreshes snapshot
  nextResponse = {{
    defer: true,
    value: {{ ok: true, status: 200, json: async () => ({{ diag_id: "d1", status: "PENDING" }}) }},
  }};
  const clickPromise = btn.click();
  const disabledWhilePending = btn.disabled;
  pendingResolve();
  await clickPromise;
  const disabledAfterSuccess = btn.disabled;

  // 2) 409 Conflict with detail shows server message as warn toast
  nextResponse = {{
    defer: false,
    value: {{
      ok: false, status: 409,
      json: async () => ({{ detail: "An interactive session is driving Brain 'brain-1'; it is not woken" }}),
    }},
  }};
  await btn.click();
  const disabledAfter409 = btn.disabled;

  // 3) 409 Conflict with message field also shows server message
  nextResponse = {{
    defer: false,
    value: {{
      ok: false, status: 409,
      json: async () => ({{ message: "Brain restart cap reached for this hour" }}),
    }},
  }};
  await btn.click();

  process.stdout.write(JSON.stringify({{
    fetchCalls,
    toasts,
    refreshCount,
    disabledWhilePending,
    disabledAfterSuccess,
    disabledAfter409,
  }}));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
        res = _run_node(script)
        self.assertTrue(res["disabledWhilePending"])
        self.assertFalse(res["disabledAfterSuccess"])
        self.assertFalse(res["disabledAfter409"])
        self.assertEqual(res["refreshCount"], 1)
        self.assertEqual(
            res["fetchCalls"],
            [
                {"method": "POST", "url": "/api/live/brains/brain-1/wake"},
                {"method": "POST", "url": "/api/live/brains/brain-1/wake"},
                {"method": "POST", "url": "/api/live/brains/brain-1/wake"},
            ],
        )
        self.assertEqual(res["toasts"][0]["kind"], "success")
        self.assertIn("brain-1", res["toasts"][0]["msg"])
        self.assertEqual(
            res["toasts"][1],
            {"msg": "An interactive session is driving Brain 'brain-1'; it is not woken", "kind": "warn"},
        )
        self.assertEqual(
            res["toasts"][2],
            {"msg": "Brain restart cap reached for this hour", "kind": "warn"},
        )

    def test_brain_card_shows_stalled_status_instead_of_running(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "cards.js", "prompt-editor.js", "inspector-agent.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  return {{
    id, textContent: "", innerHTML: "", value: "", dataset: {{}}, style: {{}},
    classList: {{ toggle() {{}}, add() {{}}, remove() {{}}, contains() {{ return false; }} }},
    addEventListener() {{}},
    querySelectorAll() {{ return []; }},
    querySelector() {{ return null; }},
  }};
}}
const els = {{}};
const ctx = {{
  els,
  makeEl,
  document: {{
    getElementById: (id) => (els[id] ||= makeEl(id)),
    addEventListener: () => {{}},
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  topologyDeliveryText: () => "",
  renderDiagnosticResultCard: () => "",
  computeExecutionOverlay: () => ({{ agentTasksMap: new Map() }}),
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

const out = vm.runInContext(`
  const now = new Date(2026, 11, 7, 10, 30, 0);
  const fifteenMinAgo = new Date(now.getTime() - 15 * 60 * 1000).toISOString();
  const resetIso = new Date(2026, 11, 7, 14, 30, 0).toISOString();

  const brainAgent = {{
    id: "brain-1", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-1", brain_ready: true,
    provider: {{ type: "claude_code" }}, connector: {{ type: "local" }},
  }};
  const canvas = {{ id: "c1", cards: [{{ entity_id: "brain-1", kind: "agent", x: 0, y: 0 }}], edges: [] }};
  appState.data = {{
    active_canvas_id: "c1",
    canvases: [canvas],
    inventory: {{ agents: [brainAgent], projects: [], envs: [] }},
  }};
  appState.live.connected = true;
  appState.live.workers = [{{ agent_id: "brain-1", node_id: "local", health: "BUSY", executor_type: "claude_code" }}];

  // 1) Normal RUNNING brain (stalled: false)
  const runningBrain = {{
    brain_id: "brain-1", managed: true, driver_state: "RUNNING", online: true,
    stalled: false, stalled_since: null, last_await_at: fifteenMinAgo, project_ids: ["p1"],
  }};
  appState.live.brains = [runningBrain];
  appState.live.inbox = {{ projectId: "p1", items: [], total: 0, loaded: true, error: null }};
  const runningDriver = getBrainDriverInfo(runningBrain, null, {{ agent: brainAgent, now }});
  const titleEl = makeEl("insp-title");
  const bodyEl = makeEl("insp-body");
  els["agent-inspector-content"] = makeEl("agent-inspector-content");
  els["agent-inspector-content"].parentNode = bodyEl;
  renderAgentInspector(titleEl, bodyEl, brainAgent, canvas.cards[0], canvas);
  const runningHtml = bodyEl.innerHTML;

  // 2) Stalled idle brain (stalled: true)
  const stalledBrain = {{
    brain_id: "brain-1", managed: true, driver_state: "RUNNING", online: true,
    stalled: true, stalled_since: fifteenMinAgo, last_await_at: fifteenMinAgo, project_ids: ["p1"],
  }};
  appState.live.brains = [stalledBrain];
  const stalledDriver = getBrainDriverInfo(stalledBrain, null, {{ agent: brainAgent, now }});
  const stalledIdentityHtml = brainIdentityHtml(stalledBrain, brainAgent);
  renderAgentInspector(titleEl, bodyEl, brainAgent, canvas.cards[0], canvas);
  const stalledHtml = bodyEl.innerHTML;

  // 3) Stalled quota brain (reason comes from matching inbox item)
  appState.live.inbox = {{
    projectId: "p1", total: 1, loaded: true, error: null,
    items: [{{
      kind: "brain_stalled", brain_id: "brain-1", reason: "quota", resume_at: resetIso, last_await_at: fifteenMinAgo,
    }}],
  }};
  const stalledQuotaLine = formatBrainStalledStatus(stalledBrain, {{ agent: brainAgent, now }});
  renderAgentInspector(titleEl, bodyEl, brainAgent, canvas.cards[0], canvas);
  const stalledQuotaHtml = bodyEl.innerHTML;

  ({{ runningDriver, runningHtml, stalledDriver, stalledIdentityHtml, stalledHtml, stalledQuotaLine, stalledQuotaHtml }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)

        # Normal running
        self.assertEqual(res["runningDriver"]["state"], "RUNNING")
        self.assertNotIn("inspector-summary-status is-stalled", res["runningHtml"])
        self.assertNotIn("data-wake-brain", res["runningHtml"])
        self.assertIn("后台常驻", res["runningHtml"])

        # Stalled (idle)
        self.assertEqual(res["stalledDriver"]["state"], "STALLED")
        self.assertEqual(res["stalledDriver"]["pillClass"], "pill-brain-warn")
        self.assertEqual(res["stalledDriver"]["detail"], "Brain Claude Brain 停下了：15 分钟没有处理事件")
        self.assertIn("inspector-summary-status is-stalled", res["stalledHtml"])
        self.assertIn("status-STALLED", res["stalledHtml"])
        self.assertIn("Brain Claude Brain 停下了：", res["stalledHtml"])
        self.assertIn("叫醒 Brain", res["stalledHtml"])
        self.assertIn("data-wake-brain=\"brain-1\"", res["stalledIdentityHtml"])

        # Stalled (quota)
        self.assertEqual(res["stalledQuotaLine"], "Brain Claude Brain 额度用完，约 14:30 恢复")
        self.assertIn("Brain Claude Brain 额度用完", res["stalledQuotaHtml"])


if __name__ == "__main__":
    unittest.main()
