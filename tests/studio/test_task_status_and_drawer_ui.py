"""Tests for F37 Step 2: §7 plain-language taskStatusLine and §6.1 slide-out Task Detail Drawer."""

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
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class TaskStatusLineTests(unittest.TestCase):
    def test_all_section7_statuses_and_missing_field_omission(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "task-status.js")]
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
  const sameDay = new Date(2026, 11, 7, 14, 30, 0).toISOString();
  const tenMinAgo = new Date(now.getTime() - 10 * 60 * 1000).toISOString();
  const fiveMinAgo = new Date(now.getTime() - 5 * 60 * 1000).toISOString();
  const tasksById = new Map([["t-dep1", {{ id: "t-dep1", title: "基础接口改造" }}], ["t-dep2", {{ id: "t-dep2", title: "补齐单测" }}]]);
  ({{
    awaitingApproval: taskStatusLine({{ status: "AWAITING_APPROVAL" }}, {{ now }}),
    pendingDepsWithTitle: taskStatusLine({{ status: "PENDING_DEPS", depends_on: ["t-dep1"] }}, {{ tasksById, now }}),
    blockedDepsMulti: taskStatusLine({{ status: "BLOCKED_DEPS", waiting: {{ reason: "dependencies", waiting_on: ["t-dep1", "t-dep2"] }} }}, {{ tasksById, now }}),
    blockedDepsMissing: taskStatusLine({{ status: "BLOCKED_DEPS" }}, {{ now }}),
    queuedNoWaiting: taskStatusLine({{ status: "QUEUED" }}, {{ now }}),
    queuedQuota: taskStatusLine({{ status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "quota", agent_id: "win-agy", resets_at: sameDay }} }}, {{ now }}),
    queuedQuotaMissing: taskStatusLine({{ status: "QUEUED", waiting: {{ reason: "quota" }} }}, {{ now }}),
    queuedBusy: taskStatusLine({{ status: "QUEUED", target_agent: "agy-a", waiting: {{ reason: "agent_busy", agent_id: "agy-a" }} }}, {{ now }}),
    queuedBusyMissing: taskStatusLine({{ status: "QUEUED", waiting: {{ reason: "agent_busy" }} }}, {{ now }}),
    queuedOffline: taskStatusLine({{ status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "agent_offline", agent_id: "win-agy" }} }}, {{ now }}),
    queuedBackoff: taskStatusLine({{ status: "QUEUED", waiting: {{ reason: "backoff", not_before: sameDay }} }}, {{ now }}),
    leased: taskStatusLine({{ status: "LEASED", target_agent: "win-agy" }}, {{ now }}),
    leasedMissing: taskStatusLine({{ status: "LEASED" }}, {{ now }}),
    runningPreparing: taskStatusLine({{ status: "RUNNING", stage: "PREPARING_WORKTREE", target_agent: "win-agy" }}, {{ now }}),
    runningExec1: taskStatusLine({{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", attempt_no: 1 }}, {{ startedAt: tenMinAgo, now }}),
    runningExec2: taskStatusLine({{ status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", attempt_no: 2 }}, {{ startedAt: tenMinAgo, now }}),
    runningExecMissing: taskStatusLine({{ status: "RUNNING", stage: "EXECUTING_AGENT" }}, {{ now }}),
    runningVerifying: taskStatusLine({{ status: "RUNNING", stage: "VERIFYING", target_agent: "win-agy" }}, {{ now }}),
    inReviewFull: taskStatusLine({{ status: "IN_REVIEW", verification: [{{ name: "pytest", passed: true }}, {{ name: "lint", passed: true }}] }}, {{ changedFilesCount: 3, now }}),
    inReviewMissingFiles: taskStatusLine({{ status: "IN_REVIEW", verification: [{{ name: "pytest", passed: true }}] }}, {{ now }}),
    inReviewMissingAll: taskStatusLine({{ status: "IN_REVIEW" }}, {{ now }}),
    needsDecisionReason: taskStatusLine({{ status: "NEEDS_DECISION", escalation_reasons: ["触碰高风险路径"] }}, {{ now }}),
    needsDecisionMissing: taskStatusLine({{ status: "NEEDS_DECISION" }}, {{ now }}),
    mergeConflict: taskStatusLine({{ status: "MERGE_CONFLICT" }}, {{ now }}),
    mergeVerifyingFull: taskStatusLine({{ status: "MERGE_VERIFYING" }}, {{ mergeCheck: {{ node_id: "win-node-1", started_at: fiveMinAgo }}, now }}),
    mergeVerifyingMissing: taskStatusLine({{ status: "MERGE_VERIFYING" }}, {{ now }}),
    accepted: taskStatusLine({{ status: "ACCEPTED" }}, {{ now }}),
    failedVerify: taskStatusLine({{ status: "FAILED_VERIFICATION", attempt_no: 2, verification: [{{ name: "pytest", passed: false }}, {{ name: "lint", passed: false, skipped: true }}] }}, {{ now }}),
    failedExecutorMissing: taskStatusLine({{ status: "FAILED_EXECUTOR" }}, {{ now }}),
    failedEnv: taskStatusLine({{ status: "FAILED_ENVIRONMENT", attempt_no: 1 }}, {{ now }}),
    failedHygiene: taskStatusLine({{ status: "FAILED_HYGIENE", attempt_no: 1 }}, {{ failureReason: "工作区有未跟踪文件", now }}),
    failedRetryable: taskStatusLine({{ status: "FAILED_RETRYABLE", attempt_no: 2 }}, {{ now }}),
    failedExhaustedCount: taskStatusLine({{ status: "FAILED_EXHAUSTED", attempt_no: 3 }}, {{ now }}),
    failedExhaustedMissing: taskStatusLine({{ status: "FAILED_EXHAUSTED" }}, {{ now }}),
    cancelled: taskStatusLine({{ status: "CANCELLED" }}, {{ now }}),
    dropped: taskStatusLine({{ status: "DROPPED" }}, {{ now }}),
  }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        for key, item in res.items():
            for bad in ("undefined", "null", "NaN"):
                self.assertNotIn(bad, item["text"], f"{key} leaked {bad}: {item}")

        expected = {
            "awaitingApproval": {"phase": "规划", "text": "Brain 拆好了，等你批准", "tone": "signal"},
            "pendingDepsWithTitle": {"phase": "规划", "text": "等「基础接口改造」合入后开始", "tone": "neutral"},
            "blockedDepsMulti": {"phase": "规划", "text": "等「基础接口改造」、「补齐单测」合入后开始", "tone": "neutral"},
            "blockedDepsMissing": {"phase": "规划", "text": "等待前置任务合入后开始", "tone": "neutral"},
            "queuedNoWaiting": {"phase": "规划", "text": "排队，马上开始", "tone": "neutral"},
            "queuedQuota": {"phase": "规划", "text": "排队：win-agy 额度用完，约 14:30 恢复", "tone": "neutral"},
            "queuedQuotaMissing": {"phase": "规划", "text": "排队：额度用完", "tone": "neutral"},
            "queuedBusy": {"phase": "规划", "text": "排队：agy-a 正在忙", "tone": "neutral"},
            "queuedBusyMissing": {"phase": "规划", "text": "排队：正在忙", "tone": "neutral"},
            "queuedOffline": {"phase": "规划", "text": "排队：win-agy 离线", "tone": "neutral"},
            "queuedBackoff": {"phase": "规划", "text": "排队：稍后重试（14:30）", "tone": "neutral"},
            "leased": {"phase": "干活", "text": "win-agy 在准备工作区", "tone": "neutral"},
            "leasedMissing": {"phase": "干活", "text": "正在准备工作区", "tone": "neutral"},
            "runningPreparing": {"phase": "干活", "text": "win-agy 在准备工作区", "tone": "neutral"},
            "runningExec1": {"phase": "干活", "text": "win-agy 在写，已用 10 分钟", "tone": "neutral"},
            "runningExec2": {"phase": "干活", "text": "win-agy 在写，已用 10 分钟（第 2 次尝试）", "tone": "neutral"},
            "runningExecMissing": {"phase": "干活", "text": "正在执行", "tone": "neutral"},
            "runningVerifying": {"phase": "跑测试", "text": "在跑验收命令", "tone": "neutral"},
            "inReviewFull": {"phase": "等你验收", "text": "2 项检查全部通过，改了 3 个文件", "tone": "signal"},
            "inReviewMissingFiles": {"phase": "等你验收", "text": "1 项检查全部通过", "tone": "signal"},
            "inReviewMissingAll": {"phase": "等你验收", "text": "已完成，等你验收", "tone": "signal"},
            "needsDecisionReason": {"phase": "等你验收", "text": "需要你决定：触碰高风险路径", "tone": "signal"},
            "needsDecisionMissing": {"phase": "等你验收", "text": "需要你决定", "tone": "signal"},
            "mergeConflict": {"phase": "等你验收", "text": "和集成分支有冲突", "tone": "signal"},
            "mergeVerifyingFull": {"phase": "合入", "text": "合并后验收中（win-node-1，已用 5 分钟）", "tone": "neutral"},
            "mergeVerifyingMissing": {"phase": "合入", "text": "合并后验收中", "tone": "neutral"},
            "accepted": {"phase": "合入", "text": "已合入集成分支", "tone": "ok"},
            "failedVerify": {"phase": "干活", "text": "第 2 次没通过：pytest 失败，会自动重试", "tone": "danger"},
            "failedExecutorMissing": {"phase": "干活", "text": "执行没通过，会自动重试", "tone": "danger"},
            "failedEnv": {"phase": "干活", "text": "第 1 次没通过，会自动重试", "tone": "danger"},
            "failedHygiene": {"phase": "干活", "text": "第 1 次没通过：工作区有未跟踪文件，会自动重试", "tone": "danger"},
            "failedRetryable": {"phase": "干活", "text": "第 2 次没通过，会自动重试", "tone": "danger"},
            "failedExhaustedCount": {"phase": "—", "text": "重试 3 次都没通过，需要你处理", "tone": "danger"},
            "failedExhaustedMissing": {"phase": "—", "text": "重试均未通过，需要你处理", "tone": "danger"},
            "cancelled": {"phase": "—", "text": "已取消", "tone": "neutral"},
            "dropped": {"phase": "—", "text": "已废弃", "tone": "neutral"},
        }
        self.assertEqual(res, expected)

    def test_timeline_says_a_quota_wait_ended_early(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "task-status.js")]
        res = _run_node(f"""
const fs = require("fs"), vm = require("vm");
const ctx = vm.createContext({{}});
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
console.log(JSON.stringify(vm.runInContext(`(() => {{
  const type = "task.quota_wait_released";
  const line = (lang) => {{
    setLang(lang, {{ persist: false, rerender: false }});
    return translateTaskEventsToTimeline([{{ event_type: type, payload: {{ agent_id: "a1", node_id: "n1" }} }}])[0]?.text;
  }};
  return {{ live: BROKER_SSE_EVENT_TYPES.includes(type), zh: line("zh"), en: line("en") }};
}})()`, ctx)));
""")
        self.assertEqual(res, {
            "live": True,
            "zh": "a1 又有额度了，任务不等重置时间，提前继续",
            "en": "a1 has quota again; the task continues without waiting for the reset",
        })


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class TaskDrawerBehaviorAndApiTests(unittest.TestCase):
    def test_drawer_renders_live_verification_and_updates_elapsed_time(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "task-status.js", "task-drawer.js")]
        script = rf"""
const fs = require("fs"), vm = require("vm");
const box = {{ dataset: {{}}, classList: {{ add() {{}}, remove() {{}} }}, querySelector: () => null, querySelectorAll: () => [] }};
const task = {{ id: "t1", title: "Test task", status: "RUNNING", stage: "VERIFYING", _live: true }};
const run = {{ id: "r1", tasks: [task] }};
const ctx = vm.createContext({{ box, run, task, findRunAndTask: () => ({{ run, task }}),
  document: {{ getElementById: (id) => id === "btn-lang-toggle" ? null : box }},
}});
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const html = vm.runInContext(`(() => {{
  Object.assign(taskDrawerState, {{ open: true, runId: run.id, taskId: task.id }});
  const started_at = "2026-12-11T01:02:03Z";
  const verification = {{ name: "<pytest>", index: 2, total: 3, started_at, tail: "line 1\\n<line 2>" }};
  task.progress = {{ verification }};
  appState.live.selectedTaskDetail = {{ taskId: task.id, data: {{ task: {{ status: "RUNNING", progress: task.progress }} }} }};
  let now = Date.parse(started_at) + 67000;
  Date.now = () => now;
  const read = () => {{ renderTaskDrawer(); return box.innerHTML; }};
  setLang("zh", {{ persist: false, rerender: false }});
  const zh = read();
  setLang("en", {{ persist: false, rerender: false }});
  const en = read();
  now += 6000;
  const tick = read();
  task.progress = {{ verification: {{ ...verification, tail: "new output" }} }};
  const newTail = read();
  task.progress = null;
  const absent = read();
  task.progress = {{ verification }};
  task.stage = "EXECUTING_AGENT";
  return {{ zh, en, tick, newTail, absent, outsideVerification: read() }};
}})()`, ctx);
console.log(JSON.stringify(html));
"""
        result = _run_node(script)
        self.assertIn("正在验收：&lt;pytest&gt;（2/3），已运行 1 分 7 秒", result["zh"])
        self.assertIn("Verifying: &lt;pytest&gt; (2/3), elapsed 1m 7s", result["en"])
        self.assertIn('<pre class="live-verify-log">line 1\n&lt;line 2&gt;</pre>', result["en"])
        self.assertIn("elapsed 1m 13s", result["tick"])
        self.assertIn('<pre class="live-verify-log">new output</pre>', result["newTail"])
        self.assertNotIn("data-verification-progress", result["absent"])
        self.assertNotIn("data-verification-progress", result["outsideVerification"])

    def test_drawer_shows_skipped_verification_as_not_run(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "task-drawer.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = vm.createContext({{}});
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const html = vm.runInContext(`(() => {{
  const report = {{ verification_results: [
    {{ name: "unit", passed: false, exit_code: 7 }},
    {{ name: "lint", passed: false, skipped: true, exit_code: null }},
  ] }};
  return Object.fromEntries(["zh", "en"].map((lang) => {{
    setLang(lang, {{ persist: false, rerender: false }});
    return [lang, _drawerTechSectionHtml({{}}, null, "", report)];
  }}));
}})()`, ctx);
console.log(JSON.stringify(html));
"""
        result = _run_node(script)
        for lang, skipped, failed in (("zh", "未运行", "失败"), ("en", "Not run", "Failed")):
            html = result[lang]
            self.assertIn(f'tone-neutral">{skipped}</span><code>lint</code></div>', html)
            self.assertIn(f'tone-danger">{failed}</span><code>unit</code>', html)
            self.assertIn("exit=7", html)
            self.assertNotIn("exit=null", html)

    def test_legacy_task_inspector_removed(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertNotIn('id="run-task-pane"', html)
        self.assertIn('id="task-drawer"', html)
        self.assertNotIn("function renderTaskInspector", (JS_DIR / "inspector.js").read_text(encoding="utf-8"))
        self.assertNotIn("function renderRunTaskPane", (JS_DIR / "run-mode.js").read_text(encoding="utf-8"))

    def test_drawer_six_sections_order_and_all_button_api_endpoints(self) -> None:
        files = [str(JS_DIR / n) for n in (
            "i18n.js", "core.js", "live.js", "task-status.js", "live-task.js",
            "inspector-diff.js", "task-drawer.js", "dag.js", "run-mode.js",
        )]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}}, listeners = {{}}, byId = new Map();
  const el = {{
    id, _html: "", textContent: "", value: "", open: false, dataset: {{}}, children: [],
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    click() {{ (listeners.click || []).forEach((fn) => fn({{ currentTarget: el, target: el, stopPropagation: () => {{}} }})); }},
    focus() {{}}, contains() {{ return false; }}, closest() {{ return null; }},
    replaceWith() {{}}, append() {{}}, appendChild() {{}},
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{
      this._html = String(v); byId.clear();
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) {{
        if (!byId.has(m[1])) {{ const c = makeEl(m[1]); byId.set(m[1], c); els[m[1]] = c; }}
      }}
    }},
    querySelector(sel) {{ return sel.startsWith("#") ? byId.get(sel.slice(1)) || null : null; }},
    querySelectorAll() {{ return []; }},
  }};
  return el;
}}
const els = {{}}, fetchCalls = [];
const ctx = {{
  els,
  document: {{
    activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)),
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}},
    createElement: () => ({{ innerHTML: "", content: {{ firstElementChild: null }} }}),
  }},
  fetch: async (url, opts = {{}}) => {{
    fetchCalls.push({{ url: String(url), method: (opts.method || "GET").toUpperCase(), body: opts.body ? JSON.parse(opts.body) : null }});
    if (String(url).includes("/diff?")) return {{ ok: true, status: 200, text: async () => JSON.stringify({{ files: [], total_files: 0 }}) }};
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, merged: true, approved_task_ids: ["t1"], queued_task_ids: ["t1"], dropped_task_ids: ["t1"] }}) }};
  }},
  prompt: (_m, d) => d || "test reason", confirm: () => true,
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshLiveSnapshot: async () => {{}},
  renderAll: () => {{ ctx.renderTaskDrawer({{ force: true }}); }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-agy", kind: "agent" }}], edges: [] }}],
      inventory: {{ agents: [{{ id: "win-agy", kind: "agent", name: "Win AGY" }}], projects: [], envs: [] }},
    }};
    appState.live.connected = true; appState.live.projectId = "p1";
    appState.live.workers = [{{ agent_id: "win-agy", executor_type: "agy", health: "READY" }}];
    appState.live.mappedRuns = normalizeBrokerRuns({{
      project_id: "p1",
      runs: [{{
        run_id: "r1", title: "Run 1", goal: "Goal", status: "ACTIVE",
        tasks: [
          {{ task_id: "t-review", title: "实现抽屉组件", task_type: "IMPLEMENT", status: "IN_REVIEW", target_agent: "win-agy", attempt_no: 1, max_retries: 3, worktree_branch: "agent/t-review", head_commit: "abcdef1234567890", verification: {{ results: [{{ name: "pytest", passed: true, exit_code: 0 }}] }} }},
          {{ task_id: "t-fail", title: "失败任务", task_type: "IMPLEMENT", status: "FAILED_EXHAUSTED", target_agent: "win-agy", attempt_no: 3, max_retries: 3 }},
          {{ task_id: "t-run", title: "进行中任务", task_type: "IMPLEMENT", status: "RUNNING", stage: "EXECUTING_AGENT", target_agent: "win-agy", attempt_no: 1, max_retries: 3 }},
          {{ task_id: "t-approve", title: "待批准任务", task_type: "IMPLEMENT", status: "AWAITING_APPROVAL", target_agent: "win-agy", attempt_no: 1, max_retries: 3 }},
        ],
      }}],
    }});
    globalThis.getCanvasRuns = () => appState.live.mappedRuns;
    globalThis.findRunAndTask = (runId, taskId) => {{
      const run = appState.live.mappedRuns.find((r) => r.id === runId);
      return {{ run, task: run?.tasks?.find((t) => t.id === taskId) || null }};
    }};

    appState.live.selectedTaskDetail = {{
      taskId: "t-review", fp: "fp-review",
      data: {{
        task: {{ task_id: "t-review", project_id: "p1", status: "IN_REVIEW", target_agent: "win-agy", spec: {{ verification: {{ commands: [] }} }} }},
        attempts: [{{ attempt_no: 1, status: "SUCCESS", report: {{ summary: "新增了任务详情抽屉并补齐单测", git: {{ changed_files: [{{ path: "a.js" }}, {{ path: "b.js" }}] }}, verification_results: [{{ name: "pytest", passed: true, exit_code: 0 }}] }} }}],
        events: [
          {{ event_type: "task.created", occurred_at: "2026-12-07T02:00:00Z", payload: {{ target_agent: "win-agy" }} }},
          {{ event_type: "task.leased", occurred_at: "2026-12-07T02:01:00Z", payload: {{ agent_id: "win-agy" }} }},
          {{ event_type: "task.progress", occurred_at: "2026-12-07T02:02:00Z", payload: {{ stage: "VERIFYING" }}, summary: "Running Verification" }},
          {{ event_type: "task.submitted", occurred_at: "2026-12-07T02:03:00Z", summary: "Submitted" }},
        ],
        logs: [{{ artifact_id: "log1", attempt_no: 1, filename: "prompt.md", content: "hello", truncated: false }}],
        artifacts: [],
      }},
    }};
    openTaskDrawer("r1", "t-review");
    const reviewHtml = document.getElementById("task-drawer-content").innerHTML;
    els["btn-drawer-accept"].click();
    openTaskDrawer("r1", "t-review", {{ openDiff: true }});
    els["btn-drawer-reject-toggle"].click();
    els["drawer-reject-input"].value = "请补齐边界测试";
    els["btn-drawer-reject-submit"].click();
    let sessionOpened = false;
    const origOpenSession = openTaskSessionModal;
    openTaskSessionModal = (rid, tid) => {{ sessionOpened = rid + ":" + tid; }};
    els["btn-drawer-continue"].click();
    openTaskSessionModal = origOpenSession;
    els["btn-drawer-drop"].click();

    appState.live.selectedTaskDetail = {{ taskId: "t-fail", fp: "fp-fail", data: {{ task: {{ task_id: "t-fail", project_id: "p1", status: "FAILED_EXHAUSTED", target_agent: "win-agy", spec: {{ verification: {{ commands: [] }} }} }}, attempts: [], events: [], logs: [], artifacts: [] }} }};
    openTaskDrawer("r1", "t-fail");
    const failHtml = document.getElementById("task-drawer-content").innerHTML;
    els["btn-drawer-retry"].click();

    appState.live.selectedTaskDetail = {{ taskId: "t-run", fp: "fp-run", data: {{ task: {{ task_id: "t-run", project_id: "p1", status: "RUNNING", target_agent: "win-agy", spec: {{ verification: {{ commands: [] }} }} }}, attempts: [], events: [], logs: [], artifacts: [] }} }};
    openTaskDrawer("r1", "t-run");
    const runHtml = document.getElementById("task-drawer-content").innerHTML;

    appState.live.selectedTaskDetail = {{ taskId: "t-approve", fp: "fp-approve", data: {{ task: {{ task_id: "t-approve", project_id: "p1", status: "AWAITING_APPROVAL", target_agent: "win-agy", spec: {{ verification: {{ commands: [] }} }} }}, attempts: [], events: [], logs: [], artifacts: [] }} }};
    openTaskDrawer("r1", "t-approve");
    els["btn-drawer-approve-task"].click();
    els["btn-drawer-reject-dag"].click();

    for (let i = 0; i < 8; i++) await Promise.resolve();
    return {{ reviewHtml, failHtml, runHtml, sessionOpened }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, fetchCalls }}));
}})();
"""
        res = _run_node(script)
        review_html = res["reviewHtml"]
        markers = ["task-drawer-header", "task-drawer-banner tone-signal", "它做了什么", 'id="tdiff-card"', 'id="drawer-process"', 'id="task-drawer-tech"', "task-drawer-foot", "task-drawer-actions"]
        positions = [review_html.find(m) for m in markers]
        for m, pos in zip(markers, positions):
            self.assertGreater(pos, -1, f"Missing section marker {m}")
        self.assertEqual(positions, sorted(positions))

        for tok in ("Win AGY", "实现抽屉组件", "1 项检查全部通过，改了 2 个文件", "新增了任务详情抽屉并补齐单测", "任务已创建，派给 win-agy", "提交等你验收", "查看改动", '<details id="task-drawer-tech" class="task-drawer-tech">', "agent/t-review", "abcdef123456", "exit=0", "prompt.md"):
            self.assertIn(tok, review_html)
        self.assertIn("task-drawer-banner tone-neutral", res["runHtml"])
        self.assertIn("还在进行中，完成后这里会写它改了什么", res["runHtml"])
        self.assertIn("task-drawer-banner tone-danger", res["failHtml"])
        self.assertEqual(res["sessionOpened"], "r1:t-review")

        calls = [(c["method"], c["url"]) for c in res["fetchCalls"]]
        for expected_call in (
            ("POST", "/api/live/tasks/t-review/accept"),
            ("POST", "/api/live/tasks/t-review/drop"),
            ("POST", "/api/live/tasks/t-fail/retry"),
            ("POST", "/api/live/runs/r1/approve-dag"),
            ("POST", "/api/live/runs/r1/reject-dag"),
        ):
            self.assertIn(expected_call, calls)
        self.assertTrue(any(m == "GET" and u.startswith("/api/live/tasks/t-review/diff?") and "project_id=p1" in u and "attempt_no=1" in u for m, u in calls))
        reject_calls = [c for c in res["fetchCalls"] if c["method"] == "POST" and c["url"] == "/api/live/tasks/t-review/reject"]
        self.assertEqual(len(reject_calls), 1)
        self.assertEqual(reject_calls[0]["body"]["review_feedback"], "请补齐边界测试")

    def test_drawer_retry_and_session_retry_continue_reject_multiline_and_preserve_draft(self) -> None:
        files = [str(JS_DIR / n) for n in (
            "i18n.js", "core.js", "live.js", "task-status.js", "live-task.js",
            "inspector-diff.js", "task-drawer.js", "dag.js", "run-mode.js",
        )]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}}, listeners = {{}}, byId = new Map(), bySel = new Map();
  const el = {{
    id, _html: "", textContent: "", value: "", open: false, dataset: {{}}, children: [],
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    dispatchEvent(t, ev = {{}}) {{ (listeners[t] || []).forEach((fn) => fn({{ currentTarget: el, target: el, stopPropagation: () => {{}}, ...ev }})); }},
    click() {{ this.dispatchEvent("click"); }},
    focus() {{}}, setSelectionRange() {{}}, contains() {{ return false; }}, closest() {{ return null; }},
    replaceWith() {{}}, append(child) {{ if (child?.id) {{ byId.set(child.id, child); els[child.id] = child; }} this.children.push(child); }}, appendChild() {{}},
    __setQuery(sel, node) {{ bySel.set(sel, node); }},
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{
      this._html = String(v); byId.clear();
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) {{
        if (!byId.has(m[1])) {{ const c = makeEl(m[1]); byId.set(m[1], c); els[m[1]] = c; }}
      }}
    }},
    querySelector(sel) {{
      if (bySel.has(sel)) return bySel.get(sel);
      if (sel.startsWith("#")) return byId.get(sel.slice(1)) || null;
      return null;
    }},
    querySelectorAll() {{ return []; }},
  }};
  return el;
}}
function makeCmdRow({{ name = "", cmd = "", timeout = "", shell = false, index = "" }} = {{}}) {{
  return {{
    classList: {{ contains: (c) => c === "post-merge-command" }},
    dataset: {{ commandIndex: String(index) }},
    querySelector: (sel) => {{
      if (sel === "[name=name]") return {{ value: name }};
      if (sel === "[name=cmd]") return {{ value: cmd }};
      if (sel === "[name=timeout_sec]") return {{ value: timeout }};
      if (sel === "[name=shell]") return {{ checked: Boolean(shell) }};
      return null;
    }},
  }};
}}
const els = {{}}, fetchCalls = [], toasts = [];
const ctx = {{
  els, makeEl, makeCmdRow, fetchCalls,
  document: {{
    activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)),
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}},
    createElement: () => ({{ innerHTML: "", content: {{ firstElementChild: null }} }}),
  }},
  fetch: async (url, opts = {{}}) => {{
    fetchCalls.push({{ url: String(url), method: (opts.method || "GET").toUpperCase(), body: opts.body ? JSON.parse(opts.body) : null }});
    return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
  }},
  prompt: (_m, d) => d || "test reason", confirm: () => true,
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshLiveSnapshot: async () => {{}},
  renderAll: () => {{ ctx.renderTaskDrawer({{ force: true }}); }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext(`showToast = (msg, level) => __toasts.push({{ msg, level }}); refreshLiveSnapshot = async () => {{}};`, Object.assign(ctx, {{ __toasts: toasts }}));

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-agy", kind: "agent" }}], edges: [] }}],
      inventory: {{ agents: [{{ id: "win-agy", kind: "agent", name: "Win AGY" }}], projects: [], envs: [] }},
    }};
    appState.live.connected = true; appState.live.projectId = "p1";
    appState.live.workers = [{{ agent_id: "win-agy", executor_type: "agy", health: "READY" }}];
    appState.live.mappedRuns = normalizeBrokerRuns({{
      project_id: "p1",
      runs: [{{
        run_id: "r1", title: "Run 1", goal: "Goal", status: "ACTIVE",
        tasks: [
          {{ task_id: "t-fail", title: "失败任务", task_type: "IMPLEMENT", status: "FAILED_EXHAUSTED", target_agent: "win-agy", attempt_no: 3, max_retries: 3 }},
        ],
      }}],
    }});
    globalThis.getCanvasRuns = () => appState.live.mappedRuns;
    globalThis.findRunAndTask = (runId, taskId) => {{
      const run = appState.live.mappedRuns.find((r) => r.id === runId);
      return {{ run, task: run?.tasks?.find((t) => t.id === taskId) || null }};
    }};
    appState.live.selectedTaskDetail = {{
      taskId: "t-fail", fp: "fp-fail",
      data: {{
        task: {{
          task_id: "t-fail", project_id: "p1", status: "FAILED_EXHAUSTED", target_agent: "win-agy",
          spec: {{ verification: {{ commands: [{{ name: "pipe", cmd: "pytest -q | cat", required: true, shell: true }}], require_clean_git_diff: false }} }},
        }},
        attempts: [], events: [], logs: [], artifacts: [],
      }},
    }};

    // 1. Task drawer retry: reject CRLF, preserve draft, then accept separate rows with shell round-trip
    openTaskDrawer("r1", "t-fail");
    const retryBox = els["retry-verify-box"];
    const retryList = makeEl();
    const retryErrEl = makeEl();
    retryBox.dataset.taskId = "t-fail";
    retryBox.dataset.dirty = "true";
    retryBox.__setQuery("[data-verify-cmd-list]", retryList);
    retryBox.__setQuery(".verify-patch-error", retryErrEl);
    retryList.children = [makeCmdRow({{ name: "pipe", cmd: "pytest -q" + String.fromCharCode(13, 10) + "git diff --check", shell: true, index: 0 }})];
    els["btn-drawer-retry"].click();
    await Promise.resolve();
    const drawerBlocked = {{
      calls: fetchCalls.length,
      errText: retryErrEl.textContent,
      boxOpen: retryBox.open,
      dirtyPreserved: retryBox.dataset.dirty === "true",
    }};

    retryList.children = [
      makeCmdRow({{ name: "pipe", cmd: "pytest -q | tail -n 10", shell: true, index: 0 }}),
      makeCmdRow({{ name: "diff", cmd: "git diff --check", shell: false }}),
    ];
    els["btn-drawer-retry"].click();
    for (let i = 0; i < 4; i++) await Promise.resolve();
    const drawerRetryCall = fetchCalls.slice();

    // 2. Task session modal retry & continue: reject LF, keep followup draft, then continue with fixed rows
    fetchCalls.length = 0;
    const titleEl = els["task-session-title"] = makeEl("task-session-title");
    const bodyEl = els["task-session-body"] = makeEl("task-session-body");
    const ctrlEl = els["task-session-controls"] = makeEl("task-session-controls");
    appState.lastTaskRef = {{ runId: "r1", taskId: "t-fail" }};
    renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, new Map());
    const sessBox = els["session-verify-patch-box"];
    const sessList = makeEl();
    const sessErrEl = makeEl();
    sessBox.dataset.taskId = "t-fail";
    sessBox.dataset.dirty = "true";
    sessBox.__setQuery("[data-verify-cmd-list]", sessList);
    sessBox.__setQuery(".verify-patch-error", sessErrEl);
    sessList.children = [makeCmdRow({{ name: "both", cmd: "pytest -q" + String.fromCharCode(10) + "git diff --check", shell: false }})];

    els["btn-session-retry"].click();
    await Promise.resolve();
    const sessionRetryBlocked = {{ calls: fetchCalls.length, errText: sessErrEl.textContent, boxOpen: sessBox.open }};

    const followupInput = els["inp-session-followup"];
    followupInput.value = "请修完这个边界并重跑";
    els["btn-session-send-followup"].click();
    await Promise.resolve();
    const sessionContinueBlocked = {{
      calls: fetchCalls.length,
      errText: sessErrEl.textContent,
      draftPreserved: followupInput.value,
    }};

    sessList.children = [
      makeCmdRow({{ name: "pipe", cmd: "pytest -q | cat", shell: true, index: 0 }}),
      makeCmdRow({{ name: "diff", cmd: "git diff --check", shell: false }}),
    ];
    els["btn-session-send-followup"].click();
    for (let i = 0; i < 20; i++) await Promise.resolve();
    const sessionContinueCall = fetchCalls.slice();

    return {{
      drawerBlocked,
      drawerRetryCall,
      sessionRetryBlocked,
      sessionContinueBlocked,
      sessionContinueCall,
      followupAfterSuccess: followupInput.value,
    }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify(res));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["drawerBlocked"]["calls"], 0)
        self.assertIn("添加命令", res["drawerBlocked"]["errText"])
        self.assertTrue(res["drawerBlocked"]["boxOpen"])
        self.assertTrue(res["drawerBlocked"]["dirtyPreserved"])
        self.assertEqual(len(res["drawerRetryCall"]), 1)
        self.assertEqual(res["drawerRetryCall"][0]["url"], "/api/live/tasks/t-fail/retry")
        self.assertEqual(res["drawerRetryCall"][0]["body"]["spec_patch"]["verification"]["commands"], [
            {"required": True, "shell": True, "name": "pipe", "cmd": "pytest -q | tail -n 10"},
            {"required": True, "name": "diff", "cmd": "git diff --check"},
        ])

        self.assertEqual(res["sessionRetryBlocked"]["calls"], 0)
        self.assertIn("添加命令", res["sessionRetryBlocked"]["errText"])
        self.assertTrue(res["sessionRetryBlocked"]["boxOpen"])
        self.assertEqual(res["sessionContinueBlocked"]["calls"], 0)
        self.assertIn("添加命令", res["sessionContinueBlocked"]["errText"])
        self.assertEqual(res["sessionContinueBlocked"]["draftPreserved"], "请修完这个边界并重跑")
        post_calls = [c for c in res["sessionContinueCall"] if c["method"] == "POST"]
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0]["url"], "/api/live/tasks/t-fail/continue")
        self.assertEqual(post_calls[0]["body"]["message"], "请修完这个边界并重跑")
        self.assertEqual(post_calls[0]["body"]["spec_patch"]["verification"]["commands"], [
            {"required": True, "shell": True, "name": "pipe", "cmd": "pytest -q | cat"},
            {"required": True, "name": "diff", "cmd": "git diff --check"},
        ])
        self.assertEqual(res["followupAfterSuccess"], "")

    def test_untouched_legacy_multiline_blocked_on_all_three_paths_and_continue_draft_handling(self) -> None:
        files = [str(JS_DIR / n) for n in (
            "i18n.js", "core.js", "live.js", "task-status.js", "live-task.js",
            "inspector-diff.js", "task-drawer.js", "dag.js", "run-mode.js",
        )]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}}, listeners = {{}}, byId = new Map(), bySel = new Map();
  const el = {{
    id, _html: "", textContent: "", value: "", open: false, dataset: {{}}, children: [],
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
    dispatchEvent(t, ev = {{}}) {{ (listeners[t] || []).forEach((fn) => fn({{ currentTarget: el, target: el, stopPropagation: () => {{}}, ...ev }})); }},
    click() {{ this.dispatchEvent("click"); }},
    focus() {{}}, setSelectionRange() {{}}, contains() {{ return false; }}, closest() {{ return null; }},
    replaceWith() {{}}, append(child) {{ if (child?.id) {{ byId.set(child.id, child); els[child.id] = child; }} this.children.push(child); }}, appendChild() {{}},
    __setQuery(sel, node) {{ bySel.set(sel, node); }},
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{
      this._html = String(v); byId.clear();
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) {{
        if (!byId.has(m[1])) {{ const c = makeEl(m[1]); byId.set(m[1], c); els[m[1]] = c; }}
      }}
    }},
    querySelector(sel) {{
      if (bySel.has(sel)) return bySel.get(sel);
      if (sel.startsWith("#")) return byId.get(sel.slice(1)) || null;
      return null;
    }},
    querySelectorAll() {{ return []; }},
  }};
  return el;
}}
function makeCmdRow({{ name = "", cmd = "", timeout = "", shell = false, index = "" }} = {{}}) {{
  return {{
    classList: {{ contains: (c) => c === "post-merge-command" }},
    dataset: {{ commandIndex: String(index) }},
    querySelector: (sel) => {{
      if (sel === "[name=name]") return {{ value: name }};
      if (sel === "[name=cmd]") return {{ value: cmd }};
      if (sel === "[name=timeout_sec]") return {{ value: timeout }};
      if (sel === "[name=shell]") return {{ checked: Boolean(shell) }};
      return null;
    }},
  }};
}}
const els = {{}}, fetchCalls = [], toasts = [];
let fetchOverride = null;
const ctx = {{
  els, makeEl, makeCmdRow, fetchCalls,
  setFetchOverride: (fn) => {{ fetchOverride = fn; }},
  document: {{
    activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)),
    querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {{}},
    createElement: () => ({{ innerHTML: "", content: {{ firstElementChild: null }} }}),
  }},
  fetch: async (url, opts = {{}}) => {{
    const call = {{ url: String(url), method: (opts.method || "GET").toUpperCase(), body: opts.body ? JSON.parse(opts.body) : null }};
    fetchCalls.push(call);
    if (fetchOverride) return await fetchOverride(call);
    return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
  }},
  prompt: (_m, d) => d || "test reason", confirm: () => true,
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  refreshLiveSnapshot: async () => {{}},
  renderAll: () => {{ ctx.renderTaskDrawer({{ force: true }}); }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext(`showToast = (msg, level) => __toasts.push({{ msg, level }}); refreshLiveSnapshot = async () => {{}};`, Object.assign(ctx, {{ __toasts: toasts }}));

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.data = {{
      active_canvas_id: "c1",
      canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-agy", kind: "agent" }}], edges: [] }}],
      inventory: {{ agents: [{{ id: "win-agy", kind: "agent", name: "Win AGY" }}], projects: [], envs: [] }},
    }};
    appState.live.connected = true; appState.live.projectId = "p1";
    appState.live.workers = [{{ agent_id: "win-agy", executor_type: "agy", health: "READY" }}];
    appState.live.mappedRuns = normalizeBrokerRuns({{
      project_id: "p1",
      runs: [{{
        run_id: "r1", title: "Run 1", goal: "Goal", status: "ACTIVE",
        tasks: [
          {{ task_id: "t-legacy", title: "历史多行任务", task_type: "IMPLEMENT", status: "FAILED_EXHAUSTED", target_agent: "win-agy", attempt_no: 2, max_retries: 3 }},
          {{ task_id: "t-valid", title: "正常单行任务", task_type: "IMPLEMENT", status: "FAILED_EXHAUSTED", target_agent: "win-agy", attempt_no: 1, max_retries: 3 }},
        ],
      }}],
    }});
    globalThis.getCanvasRuns = () => appState.live.mappedRuns;
    globalThis.findRunAndTask = (runId, taskId) => {{
      const run = appState.live.mappedRuns.find((r) => r.id === runId);
      return {{ run, task: run?.tasks?.find((t) => t.id === taskId) || null }};
    }};

    const legacyDetail = {{
      taskId: "t-legacy", fp: "fp-legacy",
      data: {{
        task: {{
          task_id: "t-legacy", project_id: "p1", status: "FAILED_EXHAUSTED", target_agent: "win-agy",
          spec: {{ verification: {{ commands: [{{ name: "legacy", cmd: "pytest -q" + String.fromCharCode(10) + "git diff --check", required: true, shell: true }}], require_clean_git_diff: false }} }},
        }},
        attempts: [], events: [], logs: [], artifacts: [],
      }},
    }};
    appState.live.selectedTaskDetail = legacyDetail;

    // 1. Task drawer retry with UNTOUCHED legacy multiline command
    openTaskDrawer("r1", "t-legacy");
    const retryOpts = els["drawer-retry-options"];
    const retryBox = els["retry-verify-box"];
    const retryList = makeEl();
    const retryErrEl = makeEl();
    retryBox.dataset.taskId = "t-legacy";
    retryBox.__setQuery("[data-verify-cmd-list]", retryList);
    retryBox.__setQuery(".verify-patch-error", retryErrEl);
    els["btn-drawer-retry"].click();
    await Promise.resolve();
    const drawerLegacyBlocked = {{
      calls: fetchCalls.length,
      optsOpen: retryOpts.open,
      boxOpen: retryBox.open,
      errText: retryErrEl.textContent,
    }};

    // Fix into two one-line rows and retry -> sends spec_patch
    retryList.children = [
      makeCmdRow({{ name: "legacy", cmd: "pytest -q", shell: true, index: 0 }}),
      makeCmdRow({{ name: "diff", cmd: "git diff --check", shell: false }}),
    ];
    retryBox.dataset.dirty = "true";
    els["btn-drawer-retry"].click();
    for (let i = 0; i < 4; i++) await Promise.resolve();
    const drawerLegacyFixedCalls = fetchCalls.slice();

    // 2. Session modal retry & continue with UNTOUCHED legacy multiline command
    fetchCalls.length = 0;
    appState.live.selectedTaskDetail = legacyDetail;
    const titleEl = els["task-session-title"] = makeEl("task-session-title");
    const bodyEl = els["task-session-body"] = makeEl("task-session-body");
    const ctrlEl = els["task-session-controls"] = makeEl("task-session-controls");
    appState.lastTaskRef = {{ runId: "r1", taskId: "t-legacy" }};
    renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, new Map());
    const sessBox = els["session-verify-patch-box"];
    const sessList = makeEl();
    const sessErrEl = makeEl();
    sessBox.dataset.taskId = "t-legacy";
    sessBox.__setQuery("[data-verify-cmd-list]", sessList);
    sessBox.__setQuery(".verify-patch-error", sessErrEl);

    els["btn-session-retry"].click();
    await Promise.resolve();
    const sessionRetryLegacyBlocked = {{
      calls: fetchCalls.length,
      boxOpen: sessBox.open,
      errText: sessErrEl.textContent,
    }};

    sessBox.open = false;
    sessErrEl.textContent = "";
    const followupInput = els["inp-session-followup"];
    followupInput.value = "继续修复并跑单测";
    els["btn-session-send-followup"].click();
    await Promise.resolve();
    const sessionContinueLegacyBlocked = {{
      calls: fetchCalls.length,
      boxOpen: sessBox.open,
      errText: sessErrEl.textContent,
      draft: followupInput.value,
    }};

    // Correct the commands, then test backend rejection retains draft
    sessList.children = [
      makeCmdRow({{ name: "legacy", cmd: "pytest -q", shell: true, index: 0 }}),
      makeCmdRow({{ name: "diff", cmd: "git diff --check", shell: false }}),
    ];
    sessBox.dataset.dirty = "true";
    setFetchOverride(async () => ({{ ok: false, status: 400, json: async () => ({{ detail: "backend rejected continue" }}) }}));
    els["btn-session-send-followup"].click();
    for (let i = 0; i < 20; i++) await Promise.resolve();
    const continueRejectedDraft = followupInput.value;
    const continueRejectedCalls = fetchCalls.slice();

    // Backend accepts corrected continue -> clears draft and sends spec_patch
    fetchCalls.length = 0;
    setFetchOverride(null);
    els["btn-session-send-followup"].click();
    for (let i = 0; i < 20; i++) await Promise.resolve();
    const continueSuccessDraft = followupInput.value;
    const continueSuccessCalls = fetchCalls.slice();

    // 3. Untouched valid commands use existing path (no spec_patch) and preserve in-flight user typing
    fetchCalls.length = 0;
    const validDetail = {{
      taskId: "t-valid", fp: "fp-valid",
      data: {{
        task: {{
          task_id: "t-valid", project_id: "p1", status: "FAILED_EXHAUSTED", target_agent: "win-agy",
          spec: {{ verification: {{ commands: [{{ name: "unit", cmd: "pytest -q", required: true }}], require_clean_git_diff: false }} }},
        }},
        attempts: [], events: [], logs: [], artifacts: [],
      }},
    }};
    appState.live.selectedTaskDetail = validDetail;
    openTaskDrawer("r1", "t-valid");
    els["btn-drawer-retry"].click();
    for (let i = 0; i < 4; i++) await Promise.resolve();
    const validDrawerRetryBody = fetchCalls[0]?.body || null;

    fetchCalls.length = 0;
    appState.live.selectedTaskDetail = validDetail;
    appState.lastTaskRef = {{ runId: "r1", taskId: "t-valid" }};
    renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, new Map());
    els["btn-session-retry"].click();
    for (let i = 0; i < 4; i++) await Promise.resolve();
    const validSessionRetryBody = fetchCalls[0]?.body || null;

    fetchCalls.length = 0;
    appState.live.selectedTaskDetail = validDetail;
    const validInput = els["inp-session-followup"];
    validInput.value = "第一条追问";
    let resolveInFlight = null;
    setFetchOverride(() => new Promise((resolve) => {{ resolveInFlight = resolve; }}));
    els["btn-session-send-followup"].click();
    await Promise.resolve();
    // User types new text while continue request is in flight
    validInput.value = "用户在请求途中新输入的草稿";
    resolveInFlight({{ ok: true, status: 200, json: async () => ({{ ok: true }}) }});
    for (let i = 0; i < 20; i++) await Promise.resolve();
    const inFlightDraftPreserved = validInput.value;
    const validContinueBody = fetchCalls[0]?.body || null;

    return {{
      drawerLegacyBlocked,
      drawerLegacyFixedCalls,
      sessionRetryLegacyBlocked,
      sessionContinueLegacyBlocked,
      continueRejectedDraft,
      continueRejectedCalls,
      continueSuccessDraft,
      continueSuccessCalls,
      validDrawerRetryBody,
      validSessionRetryBody,
      inFlightDraftPreserved,
      validContinueBody,
    }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify(res));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["drawerLegacyBlocked"]["calls"], 0)
        self.assertTrue(res["drawerLegacyBlocked"]["optsOpen"])
        self.assertTrue(res["drawerLegacyBlocked"]["boxOpen"])
        self.assertIn("添加命令", res["drawerLegacyBlocked"]["errText"])
        self.assertEqual(len(res["drawerLegacyFixedCalls"]), 1)
        self.assertEqual(res["drawerLegacyFixedCalls"][0]["url"], "/api/live/tasks/t-legacy/retry")
        self.assertEqual(res["drawerLegacyFixedCalls"][0]["body"]["spec_patch"]["verification"]["commands"], [
            {"required": True, "shell": True, "name": "legacy", "cmd": "pytest -q"},
            {"required": True, "name": "diff", "cmd": "git diff --check"},
        ])

        self.assertEqual(res["sessionRetryLegacyBlocked"]["calls"], 0)
        self.assertTrue(res["sessionRetryLegacyBlocked"]["boxOpen"])
        self.assertIn("添加命令", res["sessionRetryLegacyBlocked"]["errText"])

        self.assertEqual(res["sessionContinueLegacyBlocked"]["calls"], 0)
        self.assertTrue(res["sessionContinueLegacyBlocked"]["boxOpen"])
        self.assertIn("添加命令", res["sessionContinueLegacyBlocked"]["errText"])
        self.assertEqual(res["sessionContinueLegacyBlocked"]["draft"], "继续修复并跑单测")

        self.assertEqual(len(res["continueRejectedCalls"]), 1)
        self.assertEqual(res["continueRejectedDraft"], "继续修复并跑单测")

        self.assertEqual(len(res["continueSuccessCalls"]), 1)
        self.assertEqual(res["continueSuccessCalls"][0]["url"], "/api/live/tasks/t-legacy/continue")
        self.assertEqual(res["continueSuccessCalls"][0]["body"]["spec_patch"]["verification"]["commands"], [
            {"required": True, "shell": True, "name": "legacy", "cmd": "pytest -q"},
            {"required": True, "name": "diff", "cmd": "git diff --check"},
        ])
        self.assertEqual(res["continueSuccessDraft"], "")

        self.assertNotIn("spec_patch", res["validDrawerRetryBody"])
        self.assertNotIn("spec_patch", res["validSessionRetryBody"])
        self.assertNotIn("spec_patch", res["validContinueBody"])
        self.assertEqual(res["validContinueBody"]["message"], "第一条追问")
        self.assertEqual(res["inFlightDraftPreserved"], "用户在请求途中新输入的草稿")


if __name__ == "__main__":
    unittest.main()
