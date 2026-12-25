"""Tests for F37 Step 3 (operator inbox right pane + topbar badge) and F38 Step 2 (progress & stalled status)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
JS_DIR = STUDIO_STATIC / "js"


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class InboxFormattingAndActionsTests(unittest.TestCase):
    def test_all_inbox_kinds_wording_and_missing_fields(self) -> None:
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
  const resetIso = new Date(2026, 11, 7, 14, 30, 0).toISOString();
  ({{
    review: formatInboxItem({{
      kind: "review", task_id: "t1", task_title: "接入收件箱", agent_id: "win-agy", run_title: "F37",
      actions: [
        {{ id: "accept", method: "POST", path: "/api/live/tasks/t1/accept", body: {{ project_id: "p1" }} }},
        {{ id: "view_diff", method: "GET", path: "/api/live/tasks/t1/diff", query: {{ project_id: "p1" }} }},
      ],
    }}, {{ now }}),
    reviewMissing: formatInboxItem({{ kind: "review", actions: [{{ id: "accept", method: "POST", path: "/a" }}] }}, {{ now }}),
    needsDecision: formatInboxItem({{
      kind: "needs_decision", task_id: "t2", task_title: "改动鉴权", escalation_reasons: ["触碰高风险文件"],
      actions: [{{ id: "open_task", method: "GET", path: "/api/live/tasks/t2" }}],
    }}, {{ now }}),
    mergeConflict: formatInboxItem({{
      kind: "merge_conflict", task_id: "t3", task_title: "更新路由",
      reason: {{ conflict_files: ["a.py", "b.py"] }},
      actions: [
        {{ id: "open_task", method: "GET", path: "/api/live/tasks/t3" }},
        {{ id: "redo", method: "POST", path: "/api/live/tasks/t3/reject", input: "review_feedback" }},
      ],
    }}, {{ now }}),
    awaitingApproval: formatInboxItem({{
      kind: "awaiting_approval", run_id: "r1", run_title: "批次一", task_count: 3,
      actions: [
        {{ id: "approve", method: "POST", path: "/api/live/runs/r1/approve-dag", body: {{}} }},
        {{ id: "open_run", method: "GET", path: "/api/live/snapshot", query: {{ project_id: "p1" }} }},
      ],
    }}, {{ now }}),
    brainMessage: formatInboxItem({{
      kind: "brain_message", run_id: "r1", brain_id: "brain-1", text: "请确认是否放宽范围",
      actions: [{{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }}],
    }}, {{ now }}),
    failedExhausted: formatInboxItem({{
      kind: "failed_exhausted", task_id: "t4", task_title: "修单测", attempt_no: 3,
      reason: {{ summary: "pytest 持续失败" }},
      actions: [
        {{ id: "retry", method: "POST", path: "/api/live/tasks/t4/retry", body: {{ project_id: "p1" }} }},
        {{ id: "drop", method: "POST", path: "/api/live/tasks/t4/drop", body: {{ project_id: "p1" }} }},
      ],
    }}, {{ now }}),
    runPausedCircuit: formatInboxItem({{
      kind: "run_paused", run_id: "r1", run_title: "批次一", pause_kind: "circuit_open", paused_reason: "连续失败 3 次",
      actions: [
        {{ id: "resume", method: "POST", path: "/api/live/runs/r1/resume", body: {{ project_id: "p1" }} }},
        {{ id: "open_run", method: "GET", path: "/api/live/snapshot" }},
      ],
    }}, {{ now }}),
    runPausedEnv: formatInboxItem({{
      kind: "run_paused", run_id: "r2", pause_kind: "environment", paused_reason: "磁盘满",
      actions: [{{ id: "resume", method: "POST", path: "/api/live/runs/r2/resume" }}],
    }}, {{ now }}),
    agentQuota: formatInboxItem({{
      kind: "agent_quota", run_id: "r1", task_id: "t5", agent_id: "win-agy", task_count: 2, resets_at: resetIso,
      actions: [
        {{ id: "refresh_account", method: "POST", path: "/api/live/agents/win-agy/refresh-account" }},
        {{ id: "open_task", method: "GET", path: "/api/live/tasks/t5" }},
      ],
    }}, {{ now }}),
    nodeOffline: formatInboxItem({{
      kind: "node_offline", run_id: "r1", task_id: "t6", agent_id: "win-agy", node_ids: ["win-node"], task_count: 1,
      actions: [
        {{ id: "open_nodes", method: "GET", path: "/api/live/nodes" }},
        {{ id: "open_task", method: "GET", path: "/api/live/tasks/t6" }},
      ],
    }}, {{ now }}),
    taskStalled: formatInboxItem({{
      kind: "task_stalled", run_id: "r1", task_id: "t7", task_title: "重构渲染", agent_id: "win-agy", idle_sec: 720, last_action: "pytest",
      actions: [{{ id: "open_task", method: "GET", path: "/api/live/tasks/t7" }}],
    }}, {{ now }}),
    brainStalledIdle: formatInboxItem({{
      kind: "brain_stalled", run_id: "r1", brain_id: "brain-1", reason: "idle", resume_at: null,
      last_await_at: new Date(now.getTime() - 15 * 60 * 1000).toISOString(),
      action: {{ kind: "wake_brain", brain_id: "brain-1" }},
      actions: [{{ id: "wake_brain", method: "POST", path: "/api/live/brains/brain-1/wake" }}],
    }}, {{ now }}),
    prFailed: formatInboxItem({{
      kind: "pr_failed", run_id: "r1", run_title: "登录页", reason: {{ outcome: "not_found", summary: "GitHub returned HTTP 404" }},
      actions: [{{ id: "retry_pr", method: "POST", path: "/api/live/runs/r1/pull-request" }}],
    }}, {{ now }}),
    permissionBoth: formatInboxItem({{
      kind: "permission", run_id: "r1", task_id: "t9", task_title: "装依赖", agent_id: "win-claude", attempt_no: 1,
      reason: {{ reason: "above_ceiling", level: "edit_net", ceiling: "edit", gaps: ["write"] }},
      actions: ["allow", "lower"].map((decision) => ({{
        id: decision, method: "POST", path: "/api/live/tasks/t9/permission", body: {{ decision }},
      }})).concat([{{ id: "drop", method: "POST", path: "/api/live/tasks/t9/drop" }}]),
    }}, {{ now }}),
    permissionGaps: formatInboxItem({{
      kind: "permission", run_id: "r1", task_id: "t9", task_title: "看代码", agent_id: "acp", attempt_no: 1,
      reason: {{ reason: "not_guaranteed", level: "read", ceiling: "edit", gaps: ["write"] }},
      actions: [{{ id: "allow", method: "POST", path: "/api/live/tasks/t9/permission", body: {{ decision: "allow" }} }},
        {{ id: "drop", method: "POST", path: "/api/live/tasks/t9/drop" }}],
    }}, {{ now }}),
    needsMore: formatInboxItem({{
      kind: "needs_decision", run_id: "r1", task_id: "t9", task_title: "装依赖", agent_id: "win-claude",
      reason: {{ blockers: ["npm install 连不上网"] }},
      actions: [{{ id: "allow_continue", method: "POST", path: "/api/live/tasks/t9/retry", body: {{}} }},
        {{ id: "open_task", method: "GET", path: "/api/live/tasks/t9" }}],
    }}, {{ now }}),
    brainStalledQuota: formatInboxItem({{
      kind: "brain_stalled", run_id: "r1", brain_id: "brain-1", reason: "quota", resume_at: resetIso,
      last_await_at: new Date(now.getTime() - 15 * 60 * 1000).toISOString(),
      action: {{ kind: "wake_brain", brain_id: "brain-1" }},
      actions: [{{ id: "wake_brain", method: "POST", path: "/api/live/brains/brain-1/wake" }}],
    }}, {{ now }}),
  }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        for key, view in res.items():
            self.assertLessEqual(len(view["actions"]), 2, f"{key} exceeded 2 actions")
            for bad in ("undefined", "null", "NaN"):
                self.assertNotIn(bad, view["title"], f"{key} title leaked {bad}")
                self.assertNotIn(bad, view["desc"], f"{key} desc leaked {bad}")

        self.assertEqual(res["review"]["title"], "「接入收件箱」可以验收了")
        self.assertEqual([a["label"] for a in res["review"]["actions"]], ["验收合入", "先看改动"])
        self.assertEqual(res["reviewMissing"]["title"], "任务可以验收了")
        self.assertEqual(res["reviewMissing"]["desc"], "")

        self.assertEqual(res["needsDecision"]["title"], "「改动鉴权」需要你决定")
        self.assertIn("触碰高风险文件", res["needsDecision"]["desc"])
        self.assertEqual([a["label"] for a in res["needsDecision"]["actions"]], ["打开"])

        self.assertEqual(res["mergeConflict"]["title"], "「更新路由」合并冲突")
        self.assertIn("a.py、b.py", res["mergeConflict"]["desc"])
        self.assertEqual([a["label"] for a in res["mergeConflict"]["actions"]], ["打开", "让执行者重做"])

        self.assertEqual(res["awaitingApproval"]["title"], "Brain 拆好了任务，等你批准")
        self.assertIn("3 个待批准任务", res["awaitingApproval"]["desc"])
        self.assertEqual([a["label"] for a in res["awaitingApproval"]["actions"]], ["批准", "看任务单"])

        self.assertEqual(res["brainMessage"]["title"], "Brain 给你留言")
        self.assertIn("请确认是否放宽范围", res["brainMessage"]["desc"])
        self.assertEqual([a["label"] for a in res["brainMessage"]["actions"]], ["回复"])

        self.assertEqual(res["failedExhausted"]["title"], "「修单测」失败了，重试用尽")
        self.assertEqual([a["label"] for a in res["failedExhausted"]["actions"]], ["重试", "废弃"])

        self.assertEqual(res["runPausedCircuit"]["title"], "批次暂停：熔断")
        self.assertEqual([a["label"] for a in res["runPausedCircuit"]["actions"]], ["恢复", "打开"])
        self.assertEqual(res["runPausedEnv"]["title"], "批次暂停：环境")

        self.assertEqual(res["agentQuota"]["title"], "win-agy 额度用完")
        self.assertIn("约 14:30 恢复", res["agentQuota"]["desc"])
        self.assertEqual([a["label"] for a in res["agentQuota"]["actions"]], ["刷新额度", "改派 / 打开"])

        self.assertEqual(res["nodeOffline"]["title"], "节点 win-node 离线")
        self.assertEqual([a["label"] for a in res["nodeOffline"]["actions"]], ["打开节点中心", "查看任务"])

        self.assertEqual(res["taskStalled"]["title"], "「重构渲染」可能卡住")
        self.assertIn("12 分钟无新输出", res["taskStalled"]["desc"])
        self.assertEqual([a["label"] for a in res["taskStalled"]["actions"]], ["打开"])

        self.assertEqual(res["brainStalledIdle"]["title"], "Brain brain-1 停下了：15 分钟没有处理事件")
        self.assertEqual([a["label"] for a in res["brainStalledIdle"]["actions"]], ["叫醒 Brain"])
        self.assertEqual(res["prFailed"]["title"], "没能开 PR")
        self.assertIn("找不到 GitHub 仓库", res["prFailed"]["desc"])
        self.assertEqual([a["label"] for a in res["prFailed"]["actions"]], ["重新开 PR"])
        self.assertEqual(res["permissionBoth"]["title"], "等你同意权限：装依赖")
        self.assertEqual(
            res["permissionBoth"]["desc"],
            "win-claude 要：改项目里的代码，可以联网；你给它的上限是：改项目里的代码，不联网"
            " · win-claude 那台电脑上保证不了：不改项目外的文件",
        )
        self.assertEqual([a["label"] for a in res["permissionBoth"]["actions"]], ["允许", "按上限做"])
        self.assertEqual(res["permissionBoth"]["actions"][0]["body"], {"decision": "allow"})
        self.assertEqual(res["permissionGaps"]["desc"], "acp 那台电脑上保证不了：不改文件")
        self.assertEqual([a["label"] for a in res["permissionGaps"]["actions"]], ["允许", "废弃"])
        self.assertEqual([a["label"] for a in res["needsMore"]["actions"]], ["允许并接着做", "打开"])
        self.assertEqual(res["brainStalledQuota"]["title"], "Brain brain-1 额度用完，约 14:30 恢复")
        self.assertEqual([a["label"] for a in res["brainStalledQuota"]["actions"]], ["叫醒 Brain"])

    def test_awaiting_approval_plan_growth_reason_zh_and_en(self) -> None:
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
const out = vm.runInContext(`(() => {{
  const growthItem = {{
    kind: "awaiting_approval", run_id: "r1", run_title: "批次一", task_count: 2,
    reason: {{ kind: "plan_growth", planned: 6, added: 3, waiting: 2 }},
    actions: [{{ id: "approve", method: "POST", path: "/api/live/runs/r1/approve-dag", body: {{}} }}],
  }};
  const zeroAddedItem = {{
    kind: "awaiting_approval", run_id: "r1", task_count: 4,
    reason: {{ kind: "plan_growth", planned: 2, added: 0, waiting: 4 }},
    actions: [],
  }};
  const suggestItem = {{
    kind: "awaiting_approval", run_id: "r2", run_title: "建议批次", task_count: 3,
    actions: [],
  }};
  setLang("zh");
  const zhGrowth = formatInboxItem(growthItem);
  const zhZero = formatInboxItem(zeroAddedItem);
  const zhSuggest = formatInboxItem(suggestItem);
  setLang("en");
  const enGrowth = formatInboxItem(growthItem);
  const enSuggest = formatInboxItem(suggestItem);
  return {{ zhGrowth, zhZero, zhSuggest, enGrowth, enSuggest }};
}})()`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        self.assertEqual(res["zhGrowth"]["title"], "计划变大，等你批准")
        self.assertEqual(res["zhGrowth"]["desc"], "批次「批次一」 · 原计划 6 个任务，已追加 3 个，这次再加 2 个")
        self.assertEqual(res["zhZero"]["desc"], "原计划 2 个任务，已追加 0 个，这次再加 4 个")
        self.assertEqual(res["zhSuggest"]["title"], "Brain 拆好了任务，等你批准")
        self.assertEqual(res["zhSuggest"]["desc"], "批次「建议批次」 · 3 个待批准任务")
        self.assertEqual(res["enGrowth"]["title"], "Plan grew, awaiting your approval")
        self.assertEqual(res["enGrowth"]["desc"], 'Run "批次一" · Original plan: 6 task(s), 3 added, 2 more now')
        self.assertEqual(res["enSuggest"]["title"], "Brain planned tasks, awaiting your approval")
        self.assertEqual(res["enSuggest"]["desc"], 'Run "建议批次" · 3 task(s) awaiting approval')

    def test_inbox_rendering_topbar_count_navigation_and_action_dispatch(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "modes.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}}, listeners = {{}};
  let html = "", scrolled = false;
  return {{
    id, textContent: "", title: "", disabled: false, dataset: {{}},
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    scrollIntoView() {{ scrolled = true; }},
    appendChild() {{}}, remove() {{}},
    get _scrolled() {{ return scrolled; }},
    get innerHTML() {{ return html; }},
    set innerHTML(v) {{ html = String(v); }},
    querySelectorAll() {{ return []; }},
  }};
}}
const els = {{}}, fetchCalls = [], uiCalls = [];
const ctx = {{
  els,
  document: {{
    documentElement: makeEl("html"),
    getElementById: (id) => (els[id] ||= makeEl(id)),
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {{}},
  }},
  window: {{ location: {{ hash: "#build" }}, addEventListener: () => {{}} }},
  fetch: async (url, opts = {{}}) => {{
    const u = String(url), m = (opts.method || "GET").toUpperCase();
    fetchCalls.push({{ method: m, url: u, body: opts.body ? JSON.parse(opts.body) : null }});
    if (u.startsWith("/api/live/inbox?")) {{
      return {{ ok: true, status: 200, json: async () => ({{ project_id: "p1", total: 2, items: [
        {{ kind: "review", run_id: "r1", task_id: "t1", task_title: "T1", actions: [{{ id: "accept", method: "POST", path: "/api/live/tasks/t1/accept" }}] }},
        {{ kind: "brain_message", run_id: "r1", brain_id: "brain-1", text: "Hi", actions: [{{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages" }}] }},
      ] }}) }};
    }}
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, merged: true, approved_task_ids: ["t1"], queued_task_ids: ["t1"] }}) }};
  }},
  prompt: (_m, d) => d || "reason", confirm: () => true,
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshLiveSnapshot: async () => {{ uiCalls.push(["refreshLiveSnapshot"]); }},
  getCanvasRuns: () => [],
  renderAll: () => {{}},
  openTaskDrawer: (rid, tid, opts) => {{ uiCalls.push(["openTaskDrawer", rid, tid, Boolean(opts?.openDiff)]); }},
  openBrainChat: (opts) => {{ uiCalls.push(["openBrainChat", opts.brainId, opts.runId]); }},
  openNodeHub: async (tab, opts) => {{ uiCalls.push(["openNodeHub", tab, opts?.nodeId || ""]); }},
  focusRunInRunMode: (rid) => {{ uiCalls.push(["focusRunInRunMode", rid]); }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.studioMode = "build";
    appState.live.connected = true;
    appState.live.projectId = "p1";
    appState.live.projectRegistered = true;

    // 1) Empty inbox state
    appState.live.inbox = {{ projectId: "p1", items: [], total: 0, loaded: true, error: null }};
    renderTopbarInboxBadge();
    renderInboxPane();
    const emptyText = els["run-inbox-body"].innerHTML;
    const emptyHidden = els["btn-topbar-inbox"].classList.contains("hidden");

    // 2) Load from /api/live/inbox
    await refreshLiveInbox("p1");
    renderTopbarInboxBadge();
    renderInboxPane();
    const loadedLabel = els["topbar-inbox-label"].textContent;
    const loadedHidden = els["btn-topbar-inbox"].classList.contains("hidden");
    const loadedHtml = els["run-inbox-body"].innerHTML;

    // 3) Topbar click navigates to run mode and scrolls inbox
    navigateToInbox();
    const modeAfterNav = appState.studioMode;
    const inboxScrolled = els["run-inbox-pane"]._scrolled;

    // 4) Execute each action type
    await executeInboxAction({{ run_id: "r1", task_id: "t1" }}, {{ id: "accept", method: "POST", path: "/api/live/tasks/t1/accept" }});
    await executeInboxAction({{ run_id: "r1", task_id: "t1" }}, {{ id: "view_diff", method: "GET", path: "/api/live/tasks/t1/diff" }});
    await executeInboxAction({{ run_id: "r1", task_id: "t2" }}, {{ id: "open_task", method: "GET", path: "/api/live/tasks/t2" }});
    await executeInboxAction({{ run_id: "r1", task_id: "t3" }}, {{ id: "redo", method: "POST", path: "/api/live/tasks/t3/reject" }});
    await executeInboxAction({{ run_id: "r1" }}, {{ id: "approve", method: "POST", path: "/api/live/runs/r1/approve-dag" }});
    await executeInboxAction({{ run_id: "r1" }}, {{ id: "open_run", method: "GET", path: "/api/live/snapshot" }});
    await executeInboxAction({{ run_id: "r1", brain_id: "brain-1" }}, {{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages" }});
    await executeInboxAction({{ run_id: "r1", task_id: "t4" }}, {{ id: "retry", method: "POST", path: "/api/live/tasks/t4/retry" }});
    await executeInboxAction({{ run_id: "r1", task_id: "t4" }}, {{ id: "drop", method: "POST", path: "/api/live/tasks/t4/drop" }});
    await executeInboxAction({{ run_id: "r1" }}, {{ id: "resume", method: "POST", path: "/api/live/runs/r1/resume" }});
    await executeInboxAction({{ run_id: "r1", agent_id: "win-agy" }}, {{ id: "refresh_account", method: "POST", path: "/api/live/agents/win-agy/refresh-account" }});
    await executeInboxAction({{ run_id: "r1", agent_id: "win-agy", node_ids: ["win-node"] }}, {{ id: "open_nodes", method: "GET", path: "/api/live/nodes" }});

    return {{ emptyText, emptyHidden, loadedLabel, loadedHidden, loadedHtml, modeAfterNav, inboxScrolled }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, fetchCalls, uiCalls }}));
}})();
"""
        res = _run_node(script)
        self.assertIn("现在没有需要你处理的事", res["emptyText"])
        self.assertTrue(res["emptyHidden"])
        self.assertEqual(res["loadedLabel"], "需要你 2")
        self.assertFalse(res["loadedHidden"])
        self.assertIn("「T1」可以验收了", res["loadedHtml"])
        self.assertIn("Brain 给你留言", res["loadedHtml"])
        self.assertEqual(res["modeAfterNav"], "run")
        self.assertTrue(res["inboxScrolled"])

        calls = [(c["method"], c["url"]) for c in res["fetchCalls"]]
        for expected in (
            ("GET", "/api/live/inbox?project_id=p1"),
            ("POST", "/api/live/tasks/t1/accept"),
            ("POST", "/api/live/tasks/t3/reject"),
            ("POST", "/api/live/runs/r1/approve-dag"),
            ("POST", "/api/live/tasks/t4/retry"),
            ("POST", "/api/live/tasks/t4/drop"),
            ("POST", "/api/live/runs/r1/resume"),
            ("POST", "/api/live/agents/win-agy/refresh-account"),
        ):
            self.assertIn(expected, calls)

        self.assertIn(["openTaskDrawer", "r1", "t1", True], res["uiCalls"])
        self.assertIn(["openTaskDrawer", "r1", "t2", False], res["uiCalls"])
        self.assertIn(["focusRunInRunMode", "r1"], res["uiCalls"])
        self.assertIn(["openBrainChat", "brain-1", "r1"], res["uiCalls"])
        self.assertIn(["openNodeHub", "executors", "win-node"], res["uiCalls"])


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class F38ProgressAndStalledStatusTests(unittest.TestCase):
    def test_running_progress_sentence_omission_stalled_tone_and_drawer_last_action(self) -> None:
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

const out = vm.runInContext(`
  const now = new Date(2026, 11, 7, 10, 30, 0);
  const tenMinAgo = new Date(now.getTime() - 10 * 60 * 1000).toISOString();
  const twentyMinAgo = new Date(now.getTime() - 20 * 60 * 1000).toISOString();

  const fullProgress = taskStatusLine(
    {{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", progress: {{ started_at: tenMinAgo, files_changed: 4, idle_sec: 120, stalled: false }} }},
    {{ startedAt: twentyMinAgo, now }}
  );
  const partialNoFiles = taskStatusLine(
    {{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", progress: {{ started_at: tenMinAgo, idle_sec: 180, stalled: false }} }},
    {{ now }}
  );
  const partialNoIdle = taskStatusLine(
    {{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", progress: {{ started_at: tenMinAgo, files_changed: 2 }} }},
    {{ now }}
  );
  const stalledTask = taskStatusLine(
    {{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", progress: {{ started_at: tenMinAgo, files_changed: 1, idle_sec: 720, stalled: true, last_action: "running pytest" }} }},
    {{ now }}
  );

  // Also verify normalizeBrokerRuns preserves task.progress and drawer renders tone-signal + last_action
  appState.data = {{ active_canvas_id: "c1", canvases: [{{ id: "c1", cards: [], edges: [] }}], inventory: {{ agents: [], projects: [], envs: [] }} }};
  appState.live.mappedRuns = normalizeBrokerRuns({{
    project_id: "p1",
    runs: [{{
      run_id: "r1", title: "Run 1", status: "ACTIVE",
      tasks: [{{
        task_id: "t-stall", title: "卡住测试", status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy",
        progress: {{ started_at: tenMinAgo, files_changed: 1, idle_sec: 720, stalled: true, last_action: "running pytest" }},
      }}],
    }}],
  }});
  globalThis.findRunAndTask = (rid, tid) => {{
    const run = appState.live.mappedRuns.find((r) => r.id === rid);
    return {{ run, task: run?.tasks?.find((t) => t.id === tid) || null }};
  }};
  appState.live.selectedTaskDetail = {{
    taskId: "t-stall", fp: "fp1",
    data: {{
      task: {{ task_id: "t-stall", project_id: "p1", status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", progress: {{ started_at: tenMinAgo, files_changed: 1, idle_sec: 720, stalled: true, last_action: "running pytest" }} }},
      attempts: [], events: [], logs: [], artifacts: [],
    }},
  }};
  openTaskDrawer("r1", "t-stall");
  const drawerHtml = els["task-drawer-content"].innerHTML;

  ({{ fullProgress, partialNoFiles, partialNoIdle, stalledTask, mappedProgress: appState.live.mappedRuns[0].tasks[0].progress, drawerHtml }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        self.assertEqual(
            res["fullProgress"],
            {"phase": "干活", "text": "win-agy 在写，已用 10 分钟 · 改了 4 个文件 · 2 分钟前有动作", "tone": "neutral"},
        )
        self.assertEqual(
            res["partialNoFiles"],
            {"phase": "干活", "text": "win-agy 在写，已用 10 分钟 · 3 分钟前有动作", "tone": "neutral"},
        )
        self.assertEqual(
            res["partialNoIdle"],
            {"phase": "干活", "text": "win-agy 在写，已用 10 分钟 · 改了 2 个文件", "tone": "neutral"},
        )
        self.assertEqual(
            res["stalledTask"],
            {"phase": "干活", "text": "win-agy 在写，已用 10 分钟 · 改了 1 个文件 · 12 分钟前有动作 · 可能卡住", "tone": "signal"},
        )
        self.assertEqual(res["mappedProgress"]["last_action"], "running pytest")
        self.assertIn("task-drawer-banner tone-signal", res["drawerHtml"])
        self.assertIn("可能卡住", res["drawerHtml"])
        self.assertIn("最近动作", res["drawerHtml"])
        self.assertIn("running pytest", res["drawerHtml"])


if __name__ == "__main__":
    unittest.main()
