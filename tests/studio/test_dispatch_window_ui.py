"""Tests for F37 Step 4: one-step dispatch window (replacing live-run-modal, live-task-modal, handoff-brain-modal)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from test_chat_quota_ui import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
JS_DIR = STUDIO_STATIC / "js"


def _run_node(body: str) -> dict:
    files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "live-task.js", "cards.js", "dispatch-modal.js")]
    script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id) {{
  const classes = new Set(), attrs = {{}}, listeners = {{}};
  const el = {{
    id, value: "", textContent: "", innerHTML: "", placeholder: "", checked: false, disabled: false, open: false, dataset: {{}}, children: [],
    classList: {{
      add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, f) => {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
    }},
    setAttribute: (k, v) => {{ attrs[k] = String(v); }}, getAttribute: (k) => attrs[k] ?? null,
    addEventListener: (t, fn) => {{ (listeners[t] ||= []).push(fn); }},
    dispatchEvent: (t) => {{ (listeners[t] || []).forEach((fn) => fn({{ target: el }})); }},
    querySelector: () => null, querySelectorAll: () => [], insertAdjacentHTML: () => {{}}, focus: () => {{}},
  }};
  return el;
}}
const els = {{}}, apiCalls = [], toasts = [];
let refreshCount = 0, autonomyValue = "semi";
const ctx = {{
  document: {{
    getElementById: (id) => (els[id] ||= makeEl(id)),
    querySelector: (s) => s === 'input[name="dm-autonomy"]:checked' ? {{ value: autonomyValue }} : (s === 'input[name="dm-autonomy"][value="semi"]' ? {{ checked: true }} : null),
    querySelectorAll: () => [], addEventListener: () => {{}},
  }},
  window: {{ addEventListener: () => {{}} }}, CSS: {{ escape: (s) => String(s) }},
  encodeURIComponent, Date, Math, Map, Set, Number, Array, JSON, Boolean, Error, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  __apiCalls: apiCalls, __toasts: toasts, __setAutonomy: (v) => {{ autonomyValue = v; }},
  __refreshInc: () => {{ refreshCount += 1; }}, __getRefreshCount: () => refreshCount,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext(`
  showToast = (msg, level) => __toasts.push({{ msg, level }});
  saveNow = async () => {{}};
  refreshLiveSnapshot = async () => __refreshInc();
  renderAll = () => {{}};
  apiFetch = async (url, opts = {{}}) => {{
    const body = opts.body ? JSON.parse(opts.body) : null;
    __apiCalls.push({{ url, method: opts.method || "GET", body }});
    if (globalThis.__apiHandler) return await globalThis.__apiHandler(url, opts, body);
    if (url === "/api/live/runs" && opts.method === "POST") return {{ run: {{ run_id: "run-100", title: body?.title || "", owner_brain_id: body?.brain_agent_id || null }} }};
    if (url === "/api/live/conversations" && opts.method === "POST") return {{ conversation_id: "conv-100" }};
    if (url === "/api/live/conversations/conv-100/start") return {{ run: {{ run_id: "run-100", owner_brain_id: "brain-1" }} }};
    if (url.endsWith("/tasks") && opts.method === "POST") return {{ task: {{ task_id: "t-200" }}, dag: {{}} }};
    return {{ ok: true }};
  }};
`, ctx);
vm.runInContext(`globalThis.__run = async () => {{\n{body}\n}};`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class DispatchModalStaticHygieneTests(unittest.TestCase):
    def test_legacy_modals_removed_with_zero_residual_references(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for removed_id in ("live-run-modal", "handoff-brain-modal", "live-task-modal"):
            self.assertNotIn(f'id="{removed_id}"', html)
        self.assertIn('id="dispatch-modal"', html)
        self.assertIn("＋ 派活", html)
        self.assertNotIn("＋ 新建批次", html)
        self.assertGreater(html.find('src="/js/dispatch-modal.js"'), -1)
        self.assertLess(html.find('src="/js/dispatch-modal.js"'), html.find('src="/js/bootstrap.js"'))
        legacy_tokens = (
            "live-run-modal", "handoff-brain-modal", "live-task-modal",
            "openLiveRunModal", "openLiveTaskModal", "openHandoffBrainModal",
            "submitLiveRunFromModal", "submitLiveTaskFromModal", "submitHandoffBrainFromModal",
        )
        for path in [INDEX_HTML, STUDIO_STATIC / "styles.css", *sorted(JS_DIR.glob("*.js"))]:
            text = path.read_text(encoding="utf-8")
            for tok in legacy_tokens:
                self.assertNotIn(tok, text, f"Residual legacy token {tok!r} in {path.name}")

    def test_entry_points_wired_in_run_mode_and_agent_inspector(self) -> None:
        run_mode_js = (JS_DIR / "run-mode.js").read_text(encoding="utf-8")
        for tok in ('t("run.menuDispatch")', 't("run.menuHandoff")', "openDispatchModal({ run: activeRun })", 'openDispatchModal({ run: activeRun, mode: "handoff" })'):
            self.assertIn(tok, run_mode_js)
        i18n_js = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("在这个批次里派活", i18n_js)
        self.assertIn("交给 Brain", i18n_js)
        self.assertIn("给它派活", i18n_js)
        agent_insp_js = (JS_DIR / "inspector-agent.js").read_text(encoding="utf-8")
        self.assertIn('t("inspAgent.dispatchBtn")', agent_insp_js)
        self.assertIn("openDispatchModal({ preselectedAgentId:", agent_insp_js)


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class DispatchModalBehaviorTests(unittest.TestCase):
    def test_brain_dispatch_default_when_activated_and_connected_to_project(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [{ id: "brain-1", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-1", brain_ready: true }],
    projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-1" }], envs: [],
  },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "brain-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [{ source: "brain-1", target: "pc-1", permission: "worktree-rw" }] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [{ name: "pytest", cmd: "pytest -q", required: true }] } }];
appState.live.brains = [{ brain_id: "brain-1", online: true }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "n1" }];

openDispatchModal();
const initialMode = _dispatchState.assigneeType;
const verifySummary = document.getElementById("dm-verify-summary").textContent;
const btnDisabledBefore = document.getElementById("btn-submit-dispatch").disabled;
document.getElementById("dm-prompt").value = "重构登录模块\\n拆分 token 校验并补齐单测";
__setAutonomy("full");
let focused = null;
focusChatConversation = (id) => { focused = id; };
await submitDispatchModal();
return { initialMode, verifySummary, btnDisabledBefore, apiCalls: __apiCalls, modalHidden: document.getElementById("dispatch-modal").classList.contains("hidden"), refreshCount: __getRefreshCount(), focused };
""")
        self.assertEqual((res["initialMode"], res["verifySummary"], res["btnDisabledBefore"]), ("brain", "验收命令由 Brain 拆解时写进各任务", False))
        self.assertTrue(res["modalHidden"])
        # F54: work handed to a Brain starts in a new conversation, which then opens in run mode.
        self.assertEqual((res["refreshCount"], res["focused"]), (1, "conv-100"))
        self.assertEqual(res["apiCalls"], [
            {"url": "/api/live/conversations", "method": "POST",
             "body": {"project_id": "proj-1", "brain_id": "brain-1", "title": "重构登录模块", "autonomy": "full", "canvas_id": "c1"}},  # F61: on the canvas the operator is on
            {"url": "/api/live/conversations/conv-100/start", "method": "POST",
             "body": {"goal": "重构登录模块\n拆分 token 校验并补齐单测", "title": "重构登录模块", "auto_merge_low_risk": False}},
        ])

    def test_agent_dispatch_new_run_and_existing_run_with_more_options(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: { agents: [{ id: "agy-1", kind: "agent", name: "Win AGY", role: "worker" }], projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-1" }], envs: [] },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "agy-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [{ name: "pytest", cmd: "pytest -q", required: true }] } }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "win-1" }];

openDispatchModal({ preselectedAgentId: "agy-1" });
const mode1 = _dispatchState.assigneeType;
document.getElementById("dm-prompt").value = "补齐前端测试\\n覆盖派活窗口的两个分支";
document.getElementById("dm-scope-paths").value = "src/ma_studio/static/, tests/studio/";
document.getElementById("dm-timeout-min").value = "25";
const focusedRuns = [];
focusRunInRunMode = (runId) => focusedRuns.push(runId);
await submitDispatchModal();
const callsAfterNewRun = __apiCalls.slice();

__apiCalls.length = 0;
openDispatchModal({ run: { id: "run-existing", code: "R9", title: "已有批次", owner_brain_id: null, tasks: [{ id: "t-1", code: "t-1", title: "前置" }] } });
const mode2 = _dispatchState.assigneeType;
document.getElementById("dm-prompt").value = "修复样式对比度\\n使用主题变量";
document.getElementById("dm-depends-on").value = "t-1";
await submitDispatchModal();
return { mode1, mode2, callsAfterNewRun, callsExistingRun: __apiCalls.slice(), focusedRuns };
""")
        self.assertEqual((res["mode1"], res["mode2"]), ("agent", "agent"))
        # A new run opens in run mode (B122 ②); a task added to an existing run leaves the view where it was.
        self.assertEqual(res["focusedRuns"], ["run-100"])
        self.assertEqual([c["url"] for c in res["callsAfterNewRun"]], ["/api/live/runs", "/api/live/runs/run-100/tasks"])
        tb = res["callsAfterNewRun"][1]["body"]
        self.assertEqual((tb["title"], tb["objective_summary"], tb["target_agent"]), ("补齐前端测试", "补齐前端测试\n覆盖派活窗口的两个分支", "agy-1"))
        self.assertEqual(tb["scope"], {"paths": ["src/ma_studio/static/", "tests/studio/"]})
        self.assertEqual(tb["execution_limits"], {"timeout_sec": 1500})
        self.assertEqual(tb["verification"]["commands"][0]["cmd"], "pytest -q")
        self.assertEqual([c["url"] for c in res["callsExistingRun"]], ["/api/live/runs/run-existing/tasks"])
        self.assertEqual(res["callsExistingRun"][0]["body"]["depends_on"], ["t-1"])

    def test_handoff_to_brain_calls_owner_endpoint(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: { agents: [{ id: "brain-1", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-real" }], projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-1" }], envs: [] },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "brain-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [] } }];
appState.live.brains = [{ brain_id: "brain-real", online: true }];
openDispatchModal({ run: { id: "run-42", code: "R42", title: "操作员批次", goal: "原有目标", owner_brain_id: null, tasks: [] }, mode: "handoff" });
const submitDisabled = document.getElementById("btn-submit-dispatch").disabled;
await submitDispatchModal();
return { submitDisabled, apiCalls: __apiCalls };
""")
        self.assertFalse(res["submitDisabled"])
        self.assertEqual(res["apiCalls"], [{"url": "/api/live/runs/run-42/owner", "method": "POST", "body": {"brain_id": "brain-real"}}])

    def test_missing_verification_disables_submit_until_checked_or_filled(self) -> None:
        res = _run_node(r"""
appState.data = { active_canvas_id: "c1", inventory: { agents: [], projects: [], envs: [] }, canvases: [{ id: "c1", name: "Main", cards: [], edges: [] }] };
appState.live.connected = true;
appState.live.projectId = "proj-empty";
appState.live.projects = [{ project_id: "proj-empty", config: { default_verification_commands: [] } }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "n1" }];
bindDispatchModalEvents();
openDispatchModal({ run: { id: "run-1", code: "R1", title: "B1", tasks: [] } });
const summaryText = document.getElementById("dm-verify-summary").textContent;
const disabledInitial = document.getElementById("btn-submit-dispatch").disabled;
document.getElementById("dm-prompt").value = "测试无验收门禁\\n详细信息";
await submitDispatchModal();
const callsWhileBlocked = __apiCalls.length;

const allowChk = document.getElementById("dm-allow-empty-verify");
allowChk.checked = true;
allowChk.dispatchEvent("change");
const disabledAfterCheck = document.getElementById("btn-submit-dispatch").disabled;
await submitDispatchModal();
const allowEmptyCall = __apiCalls[0] || null;

__apiCalls.length = 0;
openDispatchModal({ run: { id: "run-1", code: "R1", title: "B1", tasks: [] } });
document.getElementById("dm-prompt").value = "填写一条验收命令\\n详细信息";
document.getElementById("dm-verify-list").children = [{
  classList: { contains: (c) => c === "post-merge-command" }, dataset: { commandIndex: "" },
  querySelector: (sel) => sel === "[name=name]" ? { value: "smoke" } : sel === "[name=cmd]" ? { value: "pytest -q" } : sel === "[name=timeout_sec]" ? { value: "60" } : null,
}];
updateDispatchVerificationUi();
const disabledAfterFill = document.getElementById("btn-submit-dispatch").disabled;
await submitDispatchModal();
return { summaryText, disabledInitial, callsWhileBlocked, disabledAfterCheck, allowEmptyCall, disabledAfterFill, filledCall: __apiCalls[0] || null };
""")
        self.assertEqual((res["summaryText"], res["disabledInitial"], res["callsWhileBlocked"]), ("这个项目还没设验收命令", True, 0))
        self.assertFalse(res["disabledAfterCheck"])
        self.assertTrue(res["allowEmptyCall"]["body"]["allow_empty_verification"])
        self.assertEqual(res["allowEmptyCall"]["body"]["verification"], {"commands": []})
        self.assertFalse(res["disabledAfterFill"])
        self.assertNotIn("allow_empty_verification", res["filledCall"]["body"])
        self.assertEqual(res["filledCall"]["body"]["verification"]["commands"], [{"required": True, "name": "smoke", "cmd": "pytest -q", "timeout_sec": 60}])

    def test_agent_list_statuses_from_snapshot_and_queueable_selection(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: { agents: [{ id: "a-idle", kind: "agent", name: "空闲执行者" }, { id: "a-busy", kind: "agent", name: "忙碌执行者" }, { id: "a-quota", kind: "agent", name: "耗尽执行者" }, { id: "a-off", kind: "agent", name: "离线执行者" }], projects: [], envs: [] },
  canvases: [{ id: "c1", name: "Main", cards: [], edges: [] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [{ name: "t", cmd: "echo ok", required: true }] } }];
const futureReset = new Date(Date.now() + 3600 * 1000).toISOString();
appState.live.workers = [
  { agent_id: "a-idle", executor_type: "agy", health: "READY", node_id: "n1", node_status: "ONLINE" },
  { agent_id: "a-busy", executor_type: "codex", health: "BUSY", node_id: "n1", node_status: "ONLINE" },
  { agent_id: "a-quota", executor_type: "codex", health: "READY", node_id: "n1", node_status: "ONLINE", account: { auth_mode: "subscription", windows: [{ name: "5h", remaining_percent: 0, resets_at: futureReset }] } },
  { agent_id: "a-off", executor_type: "agy", health: "READY", node_id: "n2", node_status: "OFFLINE" },
];
const entries = getDispatchAgentEntries();
openDispatchModal({ preselectedAgentId: "a-quota" });
return { entries, listHtml: document.getElementById("dm-agent-list").innerHTML, selected: _dispatchState.selectedAgentId };
""")
        by_id = {e["agentId"]: e for e in res["entries"]}
        self.assertEqual((by_id["a-idle"]["status"]["label"], by_id["a-idle"]["status"]["willQueue"]), ("空闲", False))
        self.assertEqual((by_id["a-busy"]["status"]["label"], by_id["a-busy"]["status"]["willQueue"]), ("忙", False))
        self.assertEqual((by_id["a-quota"]["status"]["label"], by_id["a-quota"]["status"]["willQueue"]), ("额度用完", True))
        self.assertEqual((by_id["a-off"]["status"]["label"], by_id["a-off"]["status"]["willQueue"]), ("离线", True))
        self.assertEqual(res["selected"], "a-quota")
        for tok in ("空闲执行者", "空闲", "忙碌执行者", "忙", "耗尽执行者", "额度用完", "离线执行者", "离线", "会排队"):
            self.assertIn(tok, res["listHtml"])

    def test_brain_decompose_mode_skips_verification_and_toggles_with_agent_mode(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [
      { id: "brain-1", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-1", brain_ready: true },
      { id: "agy-1", kind: "agent", name: "AGY", role: "worker" },
    ],
    projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-empty" }],
    envs: [],
  },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "brain-1", kind: "agent" }, { entity_id: "agy-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [{ source: "brain-1", target: "pc-1", permission: "worktree-rw" }] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-empty";
appState.live.projects = [{ project_id: "proj-empty", config: { default_verification_commands: [] } }];
appState.live.brains = [{ brain_id: "brain-1", online: true }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "n1" }];

bindDispatchModalEvents();
openDispatchModal();
const brainSnap = {
  mode: _dispatchState.assigneeType,
  summary: document.getElementById("dm-verify-summary").textContent,
  isBrainHint: document.getElementById("dm-verify-summary").classList.contains("is-brain-hint"),
  toggleHidden: document.getElementById("btn-dm-toggle-verify").classList.contains("hidden"),
  allowEmptyHidden: document.getElementById("dm-allow-empty-wrap").classList.contains("hidden"),
  editorHidden: document.getElementById("dm-verify-editor").classList.contains("hidden"),
  submitDisabled: document.getElementById("btn-submit-dispatch").disabled,
};

document.getElementById("dm-choice-agent").dispatchEvent("click");
const agentSnap = {
  mode: _dispatchState.assigneeType,
  summary: document.getElementById("dm-verify-summary").textContent,
  toggleHidden: document.getElementById("btn-dm-toggle-verify").classList.contains("hidden"),
  allowEmptyHidden: document.getElementById("dm-allow-empty-wrap").classList.contains("hidden"),
  submitDisabled: document.getElementById("btn-submit-dispatch").disabled,
};

document.getElementById("dm-choice-brain").dispatchEvent("click");
const backToBrainDisabled = document.getElementById("btn-submit-dispatch").disabled;
document.getElementById("dm-prompt").value = "由 Brain 规划并拆解任务\\n不要求提前填验收命令";
await submitDispatchModal();
return { brainSnap, agentSnap, backToBrainDisabled, apiCalls: __apiCalls };
""")
        self.assertEqual(res["brainSnap"], {
            "mode": "brain",
            "summary": "验收命令由 Brain 拆解时写进各任务",
            "isBrainHint": True,
            "toggleHidden": True,
            "allowEmptyHidden": True,
            "editorHidden": True,
            "submitDisabled": False,
        })
        self.assertEqual(res["agentSnap"], {
            "mode": "agent",
            "summary": "这个项目还没设验收命令",
            "toggleHidden": False,
            "allowEmptyHidden": False,
            "submitDisabled": True,
        })
        self.assertFalse(res["backToBrainDisabled"])
        self.assertEqual([call["url"] for call in res["apiCalls"]], ["/api/live/conversations", "/api/live/conversations/conv-100/start"])
        for call in res["apiCalls"]:
            self.assertNotIn("verification", call["body"])
            self.assertNotIn("allow_empty_verification", call["body"])

    def test_backend_failure_displays_reason_and_keeps_modal_open(self) -> None:
        res = _run_node(r"""
appState.data = {
  active_canvas_id: "c1",
  inventory: { agents: [{ id: "brain-1", kind: "agent", name: "Brain", role: "brain", brain_ready: true }], projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-1" }], envs: [] },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "brain-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [{ source: "brain-1", target: "pc-1", permission: "worktree-rw" }] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [{ name: "pytest", cmd: "pytest -q", required: true }] } }];
globalThis.__apiHandler = async (url) => {
  if (url === "/api/live/conversations") return { conversation_id: "conv-9" };
  if (url.endsWith("/archive")) return { ok: true };
  throw new Error("项目处于熔断状态，无法创建新批次");
};
openDispatchModal();
document.getElementById("dm-prompt").value = "触发失败测试";
await submitDispatchModal();
return { errorText: document.getElementById("dm-error").textContent, errorHidden: document.getElementById("dm-error").classList.contains("hidden"), modalHidden: document.getElementById("dispatch-modal").classList.contains("hidden"), urls: __apiCalls.map((c) => c.url) };
""")
        self.assertEqual((res["errorText"], res["errorHidden"], res["modalHidden"]), ("项目处于熔断状态，无法创建新批次", False, False))
        # The refused start leaves no empty conversation behind: it is archived, as the agent path drops its run.
        self.assertEqual(res["urls"], ["/api/live/conversations", "/api/live/conversations/conv-9/start", "/api/live/conversations/conv-9/archive"])

    def test_multiline_command_blocked_in_both_languages_and_separate_rows_submit(self) -> None:
        res = _run_node(r"""
function makeCmdRow({ name = "", cmd = "", timeout = "", shell = false, hasShellInput = true, index = "" } = {}) {
  return {
    classList: { contains: (c) => c === "post-merge-command" },
    dataset: { commandIndex: String(index) },
    querySelector: (sel) => {
      if (sel === "[name=name]") return { value: name };
      if (sel === "[name=cmd]") return { value: cmd };
      if (sel === "[name=timeout_sec]") return { value: timeout };
      if (sel === "[name=shell]") return hasShellInput ? { checked: Boolean(shell) } : null;
      return null;
    },
  };
}

appState.data = { active_canvas_id: "c1", inventory: { agents: [], projects: [], envs: [] }, canvases: [{ id: "c1", name: "Main", cards: [], edges: [] }] };
appState.live.connected = true;
appState.live.projectId = "proj-1";
appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [] } }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "n1" }];

const samples = [
  { label: "lf", lang: "zh", cmd: "pytest -q\\ngit diff --check", shell: false },
  { label: "crlf", lang: "en", cmd: "pytest -q\\r\\ngit diff --check", shell: false },
  { label: "trailing_lf", lang: "en", cmd: "pytest -q\\n", shell: false },
  { label: "shell_opt_in_lf", lang: "zh", cmd: "pytest -q | cat\\ngit diff --check", shell: true },
];
const blocked = {};
for (const s of samples) {
  __apiCalls.length = 0;
  setLang(s.lang, { persist: false, rerender: false });
  openDispatchModal({ run: { id: "run-1", code: "R1", title: "B1", tasks: [] } });
  document.getElementById("dm-prompt").value = "测试多行拦截";
  document.getElementById("dm-verify-list").children = [makeCmdRow({ name: "checks", cmd: s.cmd, shell: s.shell })];
  _dispatchState.verifyModified = true;
  updateDispatchVerificationUi();
  const disabled = document.getElementById("btn-submit-dispatch").disabled;
  const verifyErrBeforeSubmit = document.getElementById("dm-verify-error").textContent;
  await submitDispatchModal();
  blocked[s.label] = {
    disabled,
    verifyErrBeforeSubmit,
    verifyErr: document.getElementById("dm-verify-error").textContent,
    modalErr: document.getElementById("dm-error").textContent,
    apiCalls: __apiCalls.length,
  };
}

__apiCalls.length = 0;
setLang("zh", { persist: false, rerender: false });
const existingShellCmd = { name: "pipe", cmd: "pytest -q | cat", required: true, shell: true };
const rowHtmlDefault = verificationCommandRowHtml({ name: "unit", cmd: "pytest -q" }, "");
const rowHtmlShell = verificationCommandRowHtml(existingShellCmd, 0);

appState.live.projects = [{ project_id: "proj-1", config: { default_verification_commands: [existingShellCmd] } }];
openDispatchModal({ run: { id: "run-1", code: "R1", title: "B1", tasks: [] } });
document.getElementById("dm-prompt").value = "分条提交验收命令";
document.getElementById("dm-verify-list").children = [
  makeCmdRow({ name: "pipe", cmd: "pytest -q | tail -n 20", index: 0, hasShellInput: false }),
  makeCmdRow({ name: "diff", cmd: "git diff --check", timeout: "60", shell: false }),
  makeCmdRow({ name: "sh-one-line", cmd: "echo ok && git status -s", shell: true }),
];
_dispatchState.verifyModified = true;
updateDispatchVerificationUi();
const separateDisabled = document.getElementById("btn-submit-dispatch").disabled;
const separateErr = document.getElementById("dm-verify-error").textContent;
await submitDispatchModal();

return {
  blocked,
  rowHtmlDefault,
  rowHtmlShell,
  separateDisabled,
  separateErr,
  submittedCommands: __apiCalls[0]?.body?.verification?.commands || [],
  apiCallCount: __apiCalls.length,
};
""")
        for key in ("lf", "shell_opt_in_lf"):
            item = res["blocked"][key]
            self.assertTrue(item["disabled"], key)
            self.assertEqual(item["apiCalls"], 0, key)
            self.assertIn("添加命令", item["verifyErrBeforeSubmit"])
            self.assertEqual(item["verifyErr"], item["modalErr"])
        for key in ("crlf", "trailing_lf"):
            item = res["blocked"][key]
            self.assertTrue(item["disabled"], key)
            self.assertEqual(item["apiCalls"], 0, key)
            self.assertIn("Add Command", item["verifyErrBeforeSubmit"])
            self.assertEqual(item["verifyErr"], item["modalErr"])

        self.assertIn('name="shell"', res["rowHtmlDefault"])
        self.assertNotIn('name="shell" checked', res["rowHtmlDefault"])
        self.assertIn('name="shell" checked', res["rowHtmlShell"])
        self.assertFalse(res["separateDisabled"])
        self.assertEqual(res["separateErr"], "")
        self.assertEqual(res["apiCallCount"], 1)
        self.assertEqual(res["submittedCommands"], [
            {"required": True, "shell": True, "name": "pipe", "cmd": "pytest -q | tail -n 20"},
            {"required": True, "name": "diff", "cmd": "git diff --check", "timeout_sec": 60},
            {"required": True, "shell": True, "name": "sh-one-line", "cmd": "echo ok && git status -s"},
        ])

    def test_invalid_multiline_project_defaults_visible_error_and_distinguished_from_missing(self) -> None:
        res = _run_node(r"""
function makeCmdRow({ name = "", cmd = "", timeout = "", shell = false, index = "" } = {}) {
  return {
    classList: { contains: (c) => c === "post-merge-command" },
    dataset: { commandIndex: String(index) },
    querySelector: (sel) => {
      if (sel === "[name=name]") return { value: name };
      if (sel === "[name=cmd]") return { value: cmd };
      if (sel === "[name=timeout_sec]") return { value: timeout };
      if (sel === "[name=shell]") return { checked: Boolean(shell) };
      return null;
    },
  };
}

appState.data = {
  active_canvas_id: "c1",
  inventory: {
    agents: [
      { id: "brain-1", kind: "agent", name: "Claude Brain", role: "brain", brain_id: "brain-1", brain_ready: true },
      { id: "agy-1", kind: "agent", name: "AGY", role: "worker" },
    ],
    projects: [{ id: "pc-1", kind: "project", name: "Main", project_id: "proj-legacy" }],
    envs: [],
  },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "brain-1", kind: "agent" }, { entity_id: "agy-1", kind: "agent" }, { entity_id: "pc-1", kind: "project" }], edges: [{ source: "brain-1", target: "pc-1", permission: "worktree-rw" }] }],
};
appState.live.connected = true;
appState.live.projectId = "proj-legacy";
appState.live.projects = [
  { project_id: "proj-legacy", config: { default_verification_commands: [{ name: "legacy", cmd: "pytest -q\\ngit diff --check", required: true }] } },
  { project_id: "proj-empty", config: { default_verification_commands: [] } },
];
appState.live.brains = [{ brain_id: "brain-1", online: true }];
appState.live.workers = [{ agent_id: "agy-1", executor_type: "agy", health: "READY", node_id: "n1" }];
bindDispatchModalEvents();

const snapshots = {};
for (const lang of ["zh", "en"]) {
  __apiCalls.length = 0;
  setLang(lang, { persist: false, rerender: false });
  openDispatchModal({ preselectedAgentId: "agy-1" });
  document.getElementById("dm-prompt").value = "Dispatch with invalid defaults";
  const initial = {
    editorHidden: document.getElementById("dm-verify-editor").classList.contains("hidden"),
    modalErr: document.getElementById("dm-error").textContent,
    modalErrHidden: document.getElementById("dm-error").classList.contains("hidden"),
    verifyErr: document.getElementById("dm-verify-error").textContent,
    summary: document.getElementById("dm-verify-summary").textContent,
    toggleText: document.getElementById("btn-dm-toggle-verify").textContent,
    allowEmptyHidden: document.getElementById("dm-allow-empty-wrap").classList.contains("hidden"),
    submitDisabled: document.getElementById("btn-submit-dispatch").disabled,
  };
  await submitDispatchModal();
  snapshots[lang] = { initial, callsWhileInvalid: __apiCalls.length };
}

// Brain mode clears the visible verification banner; switching back to agent restores it
setLang("zh", { persist: false, rerender: false });
openDispatchModal({ preselectedAgentId: "agy-1" });
document.getElementById("dm-choice-brain").dispatchEvent("click");
const brainErrHidden = document.getElementById("dm-error").classList.contains("hidden");
const brainErrText = document.getElementById("dm-error").textContent;
document.getElementById("dm-choice-agent").dispatchEvent("click");
const backToAgentErrHidden = document.getElementById("dm-error").classList.contains("hidden");
const backToAgentErrText = document.getElementById("dm-error").textContent;

// Expanding the editor moves error display into the open editor; fixing enables submit
document.getElementById("btn-dm-toggle-verify").dispatchEvent("click");
const openEditorSnap = {
  editorHidden: document.getElementById("dm-verify-editor").classList.contains("hidden"),
  verifyErr: document.getElementById("dm-verify-error").textContent,
  modalErrHidden: document.getElementById("dm-error").classList.contains("hidden"),
};
document.getElementById("dm-prompt").value = "修复默认命令后派发";
document.getElementById("dm-verify-list").children = [
  makeCmdRow({ name: "pytest", cmd: "pytest -q", index: 0 }),
  makeCmdRow({ name: "diff", cmd: "git diff --check" }),
];
_dispatchState.verifyModified = true;
updateDispatchVerificationUi();
const fixedSnap = {
  submitDisabled: document.getElementById("btn-submit-dispatch").disabled,
  verifyErr: document.getElementById("dm-verify-error").textContent,
  modalErrHidden: document.getElementById("dm-error").classList.contains("hidden"),
  summary: document.getElementById("dm-verify-summary").textContent,
};
await submitDispatchModal();
const fixedCalls = __apiCalls.slice();

// Absent project default stays distinct from invalid defaults
appState.live.projectId = "proj-empty";
document.getElementById("dm-verify-list").children = [];
openDispatchModal({ preselectedAgentId: "agy-1" });
const missingSnap = {
  summary: document.getElementById("dm-verify-summary").textContent,
  toggleText: document.getElementById("btn-dm-toggle-verify").textContent,
  modalErr: document.getElementById("dm-error").textContent,
  modalErrHidden: document.getElementById("dm-error").classList.contains("hidden"),
  allowEmptyHidden: document.getElementById("dm-allow-empty-wrap").classList.contains("hidden"),
};

return {
  snapshots,
  brainErrHidden,
  brainErrText,
  backToAgentErrHidden,
  backToAgentErrText,
  openEditorSnap,
  fixedSnap,
  fixedCalls,
  missingSnap,
};
""")
        zh = res["snapshots"]["zh"]["initial"]
        self.assertTrue(zh["editorHidden"])
        self.assertFalse(zh["modalErrHidden"])
        self.assertIn("添加命令", zh["modalErr"])
        self.assertEqual(zh["modalErr"], zh["verifyErr"])
        self.assertNotEqual(zh["summary"], "这个项目还没设验收命令")
        self.assertIn("默认验收命令", zh["summary"])
        self.assertEqual(zh["toggleText"], "修改")
        self.assertTrue(zh["allowEmptyHidden"])
        self.assertTrue(zh["submitDisabled"])
        self.assertEqual(res["snapshots"]["zh"]["callsWhileInvalid"], 0)

        en = res["snapshots"]["en"]["initial"]
        self.assertTrue(en["editorHidden"])
        self.assertFalse(en["modalErrHidden"])
        self.assertIn("Add Command", en["modalErr"])
        self.assertEqual(en["modalErr"], en["verifyErr"])
        self.assertNotEqual(en["summary"], "No verification commands configured for this project")
        self.assertIn("default verification commands", en["summary"].lower())
        self.assertEqual(en["toggleText"], "Edit")
        self.assertTrue(en["allowEmptyHidden"])
        self.assertTrue(en["submitDisabled"])
        self.assertEqual(res["snapshots"]["en"]["callsWhileInvalid"], 0)

        self.assertTrue(res["brainErrHidden"])
        self.assertEqual(res["brainErrText"], "")
        self.assertFalse(res["backToAgentErrHidden"])
        self.assertIn("添加命令", res["backToAgentErrText"])

        self.assertFalse(res["openEditorSnap"]["editorHidden"])
        self.assertIn("添加命令", res["openEditorSnap"]["verifyErr"])
        self.assertTrue(res["openEditorSnap"]["modalErrHidden"])

        self.assertFalse(res["fixedSnap"]["submitDisabled"])
        self.assertEqual(res["fixedSnap"]["verifyErr"], "")
        self.assertTrue(res["fixedSnap"]["modalErrHidden"])
        self.assertIn("2 条", res["fixedSnap"]["summary"])
        self.assertEqual([c["url"] for c in res["fixedCalls"]], ["/api/live/runs", "/api/live/runs/run-100/tasks"])
        self.assertEqual(res["fixedCalls"][1]["body"]["verification"]["commands"], [
            {"required": True, "name": "pytest", "cmd": "pytest -q"},
            {"required": True, "name": "diff", "cmd": "git diff --check"},
        ])

        self.assertEqual(res["missingSnap"], {
            "summary": "这个项目还没设验收命令",
            "toggleText": "填写命令",
            "modalErr": "",
            "modalErrHidden": True,
            "allowEmptyHidden": False,
        })


if __name__ == "__main__":
    unittest.main()
