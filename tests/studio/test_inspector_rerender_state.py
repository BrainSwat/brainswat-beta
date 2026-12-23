"""Tests that Studio inspector preserves <details> open state and edit focus across renderInspector()."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS_DIR = STUDIO_STATIC / "js"

MINI_DOM_JS = r"""
function decodeEntities(s) {
  return String(s || "")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

function parseAttrs(attrStr) {
  const attrs = {};
  const re = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let m;
  while ((m = re.exec(attrStr || ""))) {
    const k = m[1].toLowerCase();
    const v = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : "";
    attrs[k] = decodeEntities(v);
  }
  return attrs;
}

const VOID_TAGS = new Set(["input", "br", "hr", "img", "meta", "link", "source", "col", "area", "base"]);

function createDom() {
  const document = {
    body: null,
    activeElement: null,
    documentElement: { setAttribute() {}, getAttribute() { return null; } },
    addEventListener() {},
    getElementById(id) {
      return findById(document.body, id);
    },
    querySelector(sel) {
      return document.body.querySelector(sel);
    },
    querySelectorAll(sel) {
      return document.body.querySelectorAll(sel);
    },
  };

  function makeNode(tagName, attrs = {}) {
    const tag = tagName.toUpperCase();
    const classes = new Set(String(attrs.class || "").split(/\s+/).filter(Boolean));
    const dataset = {};
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        dataset[camel] = v;
      }
    }
    const listeners = {};
    let _innerHTML = "";
    const node = {
      tagName: tag,
      id: attrs.id || "",
      name: attrs.name || "",
      type: attrs.type || (tag === "INPUT" ? "text" : ""),
      attrs: { ...attrs },
      get attributes() {
        return Object.entries(this.attrs).map(([name, value]) => ({ name, value }));
      },
      dataset,
      children: [],
      parentElement: null,
      parentNode: null,
      style: { setProperty() {} },
      disabled: "disabled" in attrs,
      scrollTop: 0,
      textContent: "",
      open: tag === "DETAILS" ? "open" in attrs : undefined,
      defaultValue: tag === "INPUT" ? (attrs.value ?? "") : tag === "TEXTAREA" ? "" : undefined,
      value: tag === "INPUT" ? (attrs.value ?? "") : tag === "TEXTAREA" ? "" : "",
      selectionStart: tag === "INPUT" || tag === "TEXTAREA" ? 0 : undefined,
      selectionEnd: tag === "INPUT" || tag === "TEXTAREA" ? 0 : undefined,
      selectionDirection: tag === "INPUT" || tag === "TEXTAREA" ? "none" : undefined,
      classList: {
        toggle(c, f) { const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); },
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      get isConnected() {
        let cur = this;
        while (cur) {
          if (cur === document.body) return true;
          cur = cur.parentElement;
        }
        return false;
      },
      get form() {
        return this.closest("form");
      },
      get firstElementChild() {
        return this.children[0] || null;
      },
      get innerHTML() {
        return _innerHTML;
      },
      set innerHTML(html) {
        if (document.activeElement && this.contains(document.activeElement) && document.activeElement !== this) {
          document.activeElement = document.body;
        }
        for (const ch of this.children) {
          ch.parentElement = null;
          ch.parentNode = null;
        }
        this.children = [];
        _innerHTML = String(html || "");
        parseInto(this, _innerHTML);
      },
      append(child) {
        if (child.parentElement) {
          const idx = child.parentElement.children.indexOf(child);
          if (idx >= 0) child.parentElement.children.splice(idx, 1);
        }
        child.parentElement = this;
        child.parentNode = this;
        this.children.push(child);
      },
      setAttribute(k, v) {
        const key = String(k).toLowerCase();
        this.attrs[key] = String(v);
        if (key === "id") this.id = String(v);
        if (key === "name") this.name = String(v);
        if (key === "open" && this.tagName === "DETAILS") this.open = true;
      },
      getAttribute(k) {
        const key = String(k).toLowerCase();
        return key in this.attrs ? this.attrs[key] : null;
      },
      addEventListener(t, fn) {
        (listeners[t] ||= []).push(fn);
      },
      async emit(t) {
        for (const fn of listeners[t] || []) await fn({ target: this, preventDefault() {} });
      },
      contains(target) {
        let cur = target;
        while (cur) {
          if (cur === this) return true;
          cur = cur.parentElement;
        }
        return false;
      },
      matches(sel) {
        return matchesSelector(this, sel);
      },
      closest(sel) {
        let cur = this;
        while (cur) {
          if (matchesSelector(cur, sel)) return cur;
          cur = cur.parentElement;
        }
        return null;
      },
      querySelector(sel) {
        return this.querySelectorAll(sel)[0] || null;
      },
      querySelectorAll(sel) {
        const out = [];
        const parts = sel.split(",").map((s) => s.trim()).filter(Boolean);
        function walk(el) {
          for (const ch of el.children) {
            if (parts.some((p) => matchesSelector(ch, p))) out.push(ch);
            walk(ch);
          }
        }
        walk(this);
        return out;
      },
      focus() {
        // Real browsers cannot focus elements inside a closed <details> (except its direct <summary>).
        let cur = this.parentElement;
        let child = this;
        while (cur) {
          if (cur.tagName === "DETAILS" && !cur.open && !(child.tagName === "SUMMARY" && child.parentElement === cur)) {
            return;
          }
          child = cur;
          cur = cur.parentElement;
        }
        if (this.isConnected) document.activeElement = this;
      },
      setSelectionRange(start, end, dir) {
        if (this.tagName !== "INPUT" && this.tagName !== "TEXTAREA") {
          throw new Error("not a text input");
        }
        if (this.tagName === "INPUT" && ["number", "checkbox", "radio"].includes(this.type)) {
          throw new Error("InvalidStateError");
        }
        this.selectionStart = start;
        this.selectionEnd = end;
        this.selectionDirection = dir || "none";
      },
    };
    return node;
  }

  function matchesSelector(el, sel) {
    if (!el || !sel) return false;
    if (sel.startsWith("#")) return el.id === sel.slice(1).replace(/\\/g, "");
    if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
    const attrM = sel.match(/^\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|([^\]]+)))?\]$/);
    if (attrM) {
      const val = el.getAttribute(attrM[1]);
      const expected = attrM[2] ?? attrM[3];
      return expected === undefined ? val !== null : val === expected.replace(/\\/g, "");
    }
    return el.tagName === sel.toUpperCase();
  }

  function findById(root, id) {
    if (!root) return null;
    if (root.id === id) return root;
    for (const ch of root.children) {
      const found = findById(ch, id);
      if (found) return found;
    }
    return null;
  }

  function parseInto(root, html) {
    const stack = [root];
    const tokenRe = /<(\/?)([a-zA-Z][a-zA-Z0-9-]*)([^>]*?)(\/?)>|([^<]+)/g;
    let m;
    while ((m = tokenRe.exec(html))) {
      if (m[5] !== undefined) {
        const cur = stack[stack.length - 1];
        if (cur && cur.tagName === "TEXTAREA") {
          const text = decodeEntities(m[5]);
          cur.defaultValue += text;
          cur.value += text;
        }
        continue;
      }
      const isClose = Boolean(m[1]);
      const tag = m[2].toLowerCase();
      const attrStr = m[3] || "";
      const isSelfClose = Boolean(m[4]) || VOID_TAGS.has(tag);
      if (isClose) {
        for (let i = stack.length - 1; i >= 1; i -= 1) {
          if (stack[i].tagName === tag.toUpperCase()) {
            stack.length = i;
            break;
          }
        }
        continue;
      }
      const node = makeNode(tag, parseAttrs(attrStr));
      stack[stack.length - 1].append(node);
      if (!isSelfClose) stack.push(node);
    }
  }

  document.body = makeNode("body");
  document.activeElement = document.body;
  const titleEl = makeNode("div", { id: "inspector-title" });
  const bodyEl = makeNode("div", { id: "inspector-body" });
  document.body.append(titleEl);
  document.body.append(bodyEl);
  return { document, titleEl, bodyEl };
}
"""


def _run_node(files: list[str], body_js: str) -> dict:
    run_js = f"(async () => {{\n{body_js}\n}})()"
    script = f"""
const fs = require("fs"), vm = require("vm");
{MINI_DOM_JS}
const {{ document, titleEl, bodyEl }} = createDom();
const ctx = {{
  document,
  CSS: {{ escape: (s) => String(s) }}, Date, Math, Map, Set, Number, Array, JSON,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  collectInfraHostIds: () => ["n1"], scheduleSave: () => {{}},
  renderDiagnosticResultCard: () => "", openDispatchModal: () => {{}}, openNodeHub: () => {{}}, openSyncModal: () => {{}},
  renderCanvas: () => {{}}, renderInventory: () => {{}},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext({json.dumps(run_js)}, ctx).then((result) => process.stdout.write(JSON.stringify(result)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


SETUP_STATE_JS = """
renderPostMergeForm = () => {};
renderCoordinationRulesForm = () => {};
const nowIso = new Date().toISOString();
appState.live.connected = true;
appState.live.projectId = "p1";
appState.live.projects = [
  {
    project_id: "p1",
    name: "BrainSwat",
    integration_commit: "abcdef123456",
    commits_ahead_of_main: 2,
    config: { default_verification_commands: [{ name: "pytest", cmd: "pytest -q", required: true }] },
  },
];
appState.live.workers = [
  {
    agent_id: "ag-brain",
    executor_type: "claude_code",
    health: "READY",
    node_id: "n1",
    max_concurrency: 2,
    available_models: ["claude-sonnet-4"],
    account: { auth_mode: "subscription", checked_at: nowIso, windows: [{ name: "5h", remaining_percent: 72 }] },
  },
];
appState.live.brains = [
  { brain_id: "brain-1", agent_id: "ag-brain", node_id: "n1", online: true, short_id: "s1", project_ids: ["p1"] },
];
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [
      {
        id: "ag-brain",
        kind: "agent",
        name: "Claude Brain",
        role: "brain",
        brain_id: "brain-1",
        provider: { type: "claude_code", model_hint: "claude-sonnet-4", reasoning_effort: "medium" },
        connector: { type: "local", endpoint: "local://ag-brain", probe_target: "claude", credential_ref: "env:KEY" },
        visibility_depth: "2",
        brain_scope: "user",
        brain_dir: "/repo/bswat",
        summary_hint: "Planner",
        base_prompt: "Base",
      },
    ],
    projects: [
      {
        id: "dir-p1",
        kind: "project",
        name: "BrainSwat",
        project_id: "p1",
        path: "/repo/bswat",
        integration_branch: "agent/integration",
        worktree_mode: true,
        summary_hint: "Main",
        base_prompt: "Proj",
      },
    ],
    envs: [
      {
        id: "env-1",
        kind: "env",
        name: "Prod SSH",
        env_type: "ssh",
        os: "linux",
        host: "10.0.0.10",
        port: 22,
        worker_node_id: "n1",
        credential_ref: "ssh-agent",
        summary_hint: "SSH",
        base_prompt: "Env",
      },
    ],
  },
  canvases: [
    {
      id: "c1",
      name: "主工作画布",
      description: "",
      cards: [
        { entity_id: "ag-brain", kind: "agent", x: 10, y: 10, canvas_prompt_override: "" },
        { entity_id: "dir-p1", kind: "project", x: 300, y: 10, canvas_prompt_override: "" },
        { entity_id: "env-1", kind: "env", x: 300, y: 200, canvas_prompt_override: "" },
      ],
      edges: [
        { id: "e1", source: "ag-brain", target: "dir-p1", direction: "bidirectional", permission: "worktree-rw", note: "rw" },
      ],
    },
  ],
};
"""

STUDIO_JS_FILES = [
    str(JS_DIR / n)
    for n in (
        "i18n.js",
        "core.js",
        "live.js",
        "live-task.js",
        "canvas.js",
        "cards.js",
        "project-dialog.js",
        "inspector.js",
        "prompt-editor.js",
        "inspector-agent.js",
        "deliver.js", "baseline-sync.js",
        "inspector-cards.js",
    )
]


class InspectorRerenderStateStaticTests(unittest.TestCase):
    def test_inspector_js_contains_state_preservation_hooks(self) -> None:
        src = (JS_DIR / "inspector.js").read_text(encoding="utf-8")
        for token in (
            "_getInspectorSelectionKey",
            "_captureInspectorUiState",
            "_restoreInspectorUiState",
            "inspectorSelectionKey",
            "openDetails",
            "setSelectionRange",
        ):
            self.assertIn(token, src)

    def test_all_inspectors_render_advanced_config_details(self) -> None:
        for fname in ("inspector.js", "inspector-agent.js", "inspector-cards.js"):
            src = (JS_DIR / fname).read_text(encoding="utf-8")
            self.assertIn('id="inspector-advanced-config"', src, f"{fname} missing inspector-advanced-config")


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class InspectorRerenderStateBehaviorTests(unittest.TestCase):
    def test_preserves_advanced_details_open_and_scroll_across_rerender(self) -> None:
        res = _run_node(
            STUDIO_JS_FILES,
            SETUP_STATE_JS
            + """
const bodyEl = document.getElementById("inspector-body");
const results = {};

for (const [label, sel] of [
  ["agent", { type: "card", id: "ag-brain" }],
  ["project", { type: "card", id: "dir-p1" }],
  ["env", { type: "card", id: "env-1" }],
  ["edge", { type: "edge", id: "e1" }],
]) {
  appState.selection = sel;
  renderInspector();
  const initialOpen = document.getElementById("inspector-advanced-config").open;

  // User opens Advanced Settings and scrolls down
  document.getElementById("inspector-advanced-config").open = true;
  bodyEl.scrollTop = 180;

  // Live refresh triggers renderInspector() for the same selection
  renderInspector();
  const openAfterRefresh = document.getElementById("inspector-advanced-config").open;
  const scrollAfterRefresh = bodyEl.scrollTop;

  // User closes Advanced Settings -> stays closed on next refresh
  document.getElementById("inspector-advanced-config").open = false;
  renderInspector();
  const closedAfterRefresh = document.getElementById("inspector-advanced-config").open;

  results[label] = { initialOpen, openAfterRefresh, scrollAfterRefresh, closedAfterRefresh };
}
return results;
""",
        )
        for label in ("agent", "project", "env", "edge"):
            self.assertFalse(res[label]["initialOpen"], f"{label} should start collapsed")
            self.assertTrue(res[label]["openAfterRefresh"], f"{label} <details> should stay open across refresh")
            self.assertEqual(res[label]["scrollAfterRefresh"], 180, f"{label} scrollTop should be preserved")
            self.assertFalse(res[label]["closedAfterRefresh"], f"{label} closed <details> should stay closed")

    def test_preserves_focus_caret_and_dirty_value_across_rerender(self) -> None:
        res = _run_node(
            STUDIO_JS_FILES,
            SETUP_STATE_JS
            + """
// 1. Editing an input inside <details id="inspector-advanced-config">
appState.selection = { type: "card", id: "ag-brain" };
renderInspector();
document.getElementById("inspector-advanced-config").open = true;
const dirInput = document.getElementById("inp-brain-dir");
dirInput.focus();
dirInput.value = "/repo/bswat-wip";
dirInput.setSelectionRange(6, 11);

// Live refresh updates worker quota and re-renders inspector
appState.live.workers[0].account.windows[0].remaining_percent = 65;
renderInspector();

const afterAgent = {
  detailsOpen: document.getElementById("inspector-advanced-config").open,
  activeId: document.activeElement?.id || null,
  value: document.getElementById("inp-brain-dir").value,
  selStart: document.getElementById("inp-brain-dir").selectionStart,
  selEnd: document.getElementById("inp-brain-dir").selectionEnd,
};

// 2. Focused <select> inside <details> stays focused
const depthSel = document.getElementById("inp-depth");
depthSel.focus();
renderInspector();
const afterSelect = {
  detailsOpen: document.getElementById("inspector-advanced-config").open,
  activeId: document.activeElement?.id || null,
};

// 3. Focused <summary> stays focused
const summaryEl = document.getElementById("inspector-advanced-config").querySelector("summary");
summaryEl.focus();
renderInspector();
const afterSummary = {
  detailsOpen: document.getElementById("inspector-advanced-config").open,
  activeTag: document.activeElement?.tagName || null,
};

// 4. Switching selection resets <details> and does not leak focus or edited value
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
const afterSwitch = {
  detailsOpen: document.getElementById("inspector-advanced-config").open,
  activeId: document.activeElement?.id || null,
};

// 5. Project quick-verify input (in the project's Settings, B136): dirty value preserved; clean focused input
// accepts server update
document.getElementById("project-settings").open = true;
const qvDirty = document.getElementById("inp-project-quick-verify");
qvDirty.focus();
qvDirty.value = "pytest -k inspector";
qvDirty.setSelectionRange(9, 9);
renderInspector();
const afterDirtyQv = {
  activeId: document.activeElement?.id || null,
  value: document.getElementById("inp-project-quick-verify").value,
  selStart: document.getElementById("inp-project-quick-verify").selectionStart,
};

// Reset by switching away and back so quick-verify is clean (not user-edited)
appState.selection = null;
renderInspector();
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
document.getElementById("project-settings").open = true;
document.getElementById("inp-project-quick-verify").focus();
appState.live.projects[0].config.default_verification_commands[0].cmd = "pytest -v";
renderInspector();
const afterCleanQv = {
  activeId: document.activeElement?.id || null,
  value: document.getElementById("inp-project-quick-verify").value,
};

return { afterAgent, afterSelect, afterSummary, afterSwitch, afterDirtyQv, afterCleanQv };
""",
        )
        self.assertTrue(res["afterAgent"]["detailsOpen"])
        self.assertEqual(res["afterAgent"]["activeId"], "inp-brain-dir")
        self.assertEqual(res["afterAgent"]["value"], "/repo/bswat-wip")
        self.assertEqual(res["afterAgent"]["selStart"], 6)
        self.assertEqual(res["afterAgent"]["selEnd"], 11)

        self.assertTrue(res["afterSelect"]["detailsOpen"])
        self.assertEqual(res["afterSelect"]["activeId"], "inp-depth")

        self.assertTrue(res["afterSummary"]["detailsOpen"])
        self.assertEqual(res["afterSummary"]["activeTag"], "SUMMARY")

        self.assertFalse(res["afterSwitch"]["detailsOpen"])
        self.assertNotEqual(res["afterSwitch"]["activeId"], "inp-brain-dir")

        self.assertEqual(res["afterDirtyQv"]["activeId"], "inp-project-quick-verify")
        self.assertEqual(res["afterDirtyQv"]["value"], "pytest -k inspector")
        self.assertEqual(res["afterDirtyQv"]["selStart"], 9)

        self.assertEqual(res["afterCleanQv"]["activeId"], "inp-project-quick-verify")
        self.assertEqual(res["afterCleanQv"]["value"], "pytest -v")

    def test_landing_editor_saves_separately_and_preserves_pending_edits(self) -> None:
        res = _run_node(
            STUDIO_JS_FILES,
            SETUP_STATE_JS + """
setLang("zh", { persist: false, rerender: false });
const config = appState.live.projects[0].config;
config.land_verification_commands = [{ name: "full", cmd: "pytest", required: true }];
appState.selection = { type: "card", id: "dir-p1" };
const calls = [];
apiFetch = async (url, opts) => {
  const payload = JSON.parse(opts.body);
  calls.push({ url, method: opts.method, payload });
  config.land_verification_commands = payload.commands;
};
refreshLiveSnapshot = async () => { renderInspector(); };
showToast = () => {};
renderInspector();
const form = document.getElementById("land-verification-form");
const help = form.parentElement.innerHTML;
const input = form.querySelector('[name="cmd"]');
input.value = "pytest -n 6";
await form.emit("input");
renderInspector();
const reused = document.getElementById("land-verification-form") === form;
await form.emit("submit");
return { calls, help, reused, defaultValue: document.getElementById("inp-project-quick-verify").value };
""",
        )
        self.assertIn("每个批次的任务都结束时也在集成分支上跑一次（收尾验收）", res["help"])
        self.assertTrue(res["reused"])
        self.assertEqual(res["defaultValue"], "pytest -q")
        self.assertEqual(res["calls"], [{
            "url": "/api/live/projects/p1/land-verification",
            "method": "PUT",
            "payload": {"commands": [{"name": "full", "cmd": "pytest -n 6", "required": True}]},
        }])

    def test_prepare_editor_saves_to_its_own_route(self) -> None:
        """F59: the environment prepare commands share the command editor but not the verification lists."""
        res = _run_node(
            STUDIO_JS_FILES,
            SETUP_STATE_JS + """
setLang("zh", { persist: false, rerender: false });
const config = appState.live.projects[0].config;
config.prepare_commands = [{ name: "sync", cmd: "uv sync --locked", timeout_sec: 900 }];
appState.selection = { type: "card", id: "dir-p1" };
const calls = [];
apiFetch = async (url, opts) => {
  const payload = JSON.parse(opts.body);
  calls.push({ url, method: opts.method, payload });
  config.prepare_commands = payload.commands;
};
refreshLiveSnapshot = async () => { renderInspector(); };
showToast = () => {};
renderInspector();
const form = document.getElementById("prepare-commands-form");
const help = form.parentElement.innerHTML;
form.querySelector('[name="cmd"]').value = "npm ci";
await form.emit("input");
await form.emit("submit");
return {
  calls, help,
  landCmds: config.land_verification_commands || null,
  defaultValue: document.getElementById("inp-project-quick-verify").value,
};
""",
        )
        self.assertIn("准备环境命令", res["help"])
        self.assertIn("如 uv sync --locked、npm ci；每个任务开工前在工作树里先跑", res["help"])
        self.assertIsNone(res["landCmds"])
        self.assertEqual(res["defaultValue"], "pytest -q")
        self.assertEqual(res["calls"], [{
            "url": "/api/live/projects/p1/prepare-commands",
            "method": "PUT",
            "payload": {"commands": [{"name": "sync", "cmd": "npm ci", "required": True, "timeout_sec": 900}]},
        }])

    def test_closing_check_node_select_saves_clears_shows_offline_and_preserves_unsaved(self) -> None:
        """B172: closing-check node selector saves/clears, shows offline & missing nodes, and survives rerender."""
        res = _run_node(
            STUDIO_JS_FILES,
            SETUP_STATE_JS + """
setLang("zh", { persist: false, rerender: false });
const config = appState.live.projects[0].config;
config.land_verification_commands = [{ name: "full", cmd: "pytest", required: true }];
appState.live.workerNodes = [
  { node_id: "n1", node_status: "ONLINE" },
  { node_id: "n2", node_status: "OFFLINE" },
];
appState.selection = { type: "card", id: "dir-p1" };
const calls = [];
apiFetch = async (url, opts) => {
  const payload = JSON.parse(opts.body);
  calls.push({ url, method: opts.method, payload });
  if (url.endsWith("/closing-check-node")) {
    if (payload.node_id) config.closing_check_node_id = payload.node_id;
    else delete config.closing_check_node_id;
  } else if (url.endsWith("/land-verification")) {
    config.land_verification_commands = payload.commands;
  }
};
refreshLiveSnapshot = async () => { renderInspector(); };
showToast = () => {};

// 1. Default Auto, choose n1 without saving -> rerender keeps selection and command edits
renderInspector();
const form = document.getElementById("land-verification-form");
const initialHtml = form.parentElement.innerHTML;
const select = form.querySelector('[name="closing_check_node_id"]');
select.value = "n1";
await select.emit("change");
renderInspector();
const reused = document.getElementById("land-verification-form") === form;
const keptVal = document.getElementById("land-verification-form").querySelector('[name="closing_check_node_id"]').value;
await form.emit("submit");

// 2. Saved offline node stays selected and marked offline
config.closing_check_node_id = "n2";
renderInspector();
const offlineHtml = document.getElementById("land-verification-form").parentElement.innerHTML;
const offlineVal = document.getElementById("land-verification-form").querySelector('[name="closing_check_node_id"]').value;

// 3. Saved node missing from workerNodes still shows its ID (never silently Auto)
config.closing_check_node_id = "gone-box";
renderInspector();
const missingHtml = document.getElementById("land-verification-form").parentElement.innerHTML;
const missingVal = document.getElementById("land-verification-form").querySelector('[name="closing_check_node_id"]').value;

// 4. Restore Auto and save
const formAfter = document.getElementById("land-verification-form");
const selAfter = formAfter.querySelector('[name="closing_check_node_id"]');
selAfter.value = "";
await selAfter.emit("change");
await formAfter.emit("submit");

// 5. Default verification form must not include closing-check node selector
const defaultHasSelect = Boolean(document.getElementById("default-verification-form").querySelector('[name="closing_check_node_id"]'));

return { initialHtml, reused, keptVal, offlineHtml, offlineVal, missingHtml, missingVal, calls, defaultHasSelect };
""",
        )
        self.assertIn("收尾检查在哪台机器上跑", res["initialHtml"])
        self.assertIn("n2（离线）", res["initialHtml"])
        self.assertTrue(res["reused"])
        self.assertEqual(res["keptVal"], "n1")
        self.assertEqual(res["offlineVal"], "n2")
        self.assertIn('value="n2" selected', res["offlineHtml"])
        self.assertEqual(res["missingVal"], "gone-box")
        self.assertIn("gone-box（已不在节点列表）", res["missingHtml"])
        self.assertFalse(res["defaultHasSelect"])
        self.assertEqual(res["calls"], [
            {"url": "/api/live/projects/p1/closing-check-node", "method": "PUT", "payload": {"node_id": "n1"}},
            {"url": "/api/live/projects/p1/closing-check-node", "method": "PUT", "payload": {"node_id": ""}},
        ])


if __name__ == "__main__":
    unittest.main()
