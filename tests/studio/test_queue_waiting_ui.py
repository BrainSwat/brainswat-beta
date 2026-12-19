"""Studio frontend tests for B55: rendering Chinese waiting reasons in task lists, DAG cards, and task details."""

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
I18N_JS = STUDIO_STATIC / "js" / "i18n.js"
CORE_JS = STUDIO_STATIC / "js" / "core.js"
LIVE_JS = STUDIO_STATIC / "js" / "live.js"
TASK_STATUS_JS = STUDIO_STATIC / "js" / "task-status.js"
TASK_DRAWER_JS = STUDIO_STATIC / "js" / "task-drawer.js"
DAG_JS = STUDIO_STATIC / "js" / "dag.js"
RUN_MODE_JS = STUDIO_STATIC / "js" / "run-mode.js"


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
class QueueWaitingUiTests(unittest.TestCase):
    def test_format_task_waiting_text_and_local_time(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const ctx = {{
  document: {{
    getElementById: () => null,
    addEventListener: () => {{}},
  }},
  Date,
  Map,
  Set,
  Number,
  Array,
  JSON,
  URLSearchParams,
  clearInterval: () => {{}},
  setInterval: () => 0,
  clearTimeout: () => {{}},
  setTimeout: () => 0,
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(TASK_STATUS_JS))}, "utf8"), ctx);

const out = vm.runInContext(`
  const nowLocal = new Date(2026, 11, 7, 10, 0, 0);
  const sameDay = new Date(2026, 11, 7, 14, 30, 0).toISOString();
  const nextDay = new Date(2026, 11, 8, 9, 5, 0).toISOString();
  const scopedTask = {{ raw_status: "QUEUED", waiting: {{ reason: "scope_overlap", other_task_id: "t-earlier" }} }};
  const result = {{
    quotaSameDay: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "quota", agent_id: "win-agy", resets_at: sameDay }} }},
      undefined,
      nowLocal
    ),
    quotaNextDay: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "quota", agent_id: "win-agy", resets_at: nextDay }} }},
      undefined,
      nowLocal
    ),
    backoff: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "backoff", not_before: sameDay }} }},
      undefined,
      nowLocal
    ),
    deps: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "dependencies", waiting_on: ["t-abc"] }} }},
      undefined,
      nowLocal
    ),
    blockedDeps: formatTaskWaitingText(
      {{ raw_status: "BLOCKED_DEPS", target_agent: "win-agy", waiting: {{ reason: "dependencies", waiting_on: ["t-a", "t-b"] }} }},
      undefined,
      nowLocal
    ),
    scopeOverlap: formatTaskWaitingText(scopedTask),
    scopeOverlapStatus: taskStatusLine(scopedTask).text,
    busy: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "agy-a", waiting: {{ reason: "agent_busy", agent_id: "agy-a" }} }},
      undefined,
      nowLocal
    ),
    offline: formatTaskWaitingText(
      {{ raw_status: "QUEUED", target_agent: "win-agy", waiting: {{ reason: "agent_offline", agent_id: "win-agy" }} }},
      undefined,
      nowLocal
    ),
    runningIgnored: formatTaskWaitingText(
      {{ raw_status: "RUNNING", target_agent: "win-agy", waiting: {{ reason: "agent_offline", agent_id: "win-agy" }} }},
      undefined,
      nowLocal
    ),
  }};
  setLang("en", {{ persist: false, rerender: false }});
  result.scopeOverlapEn = formatTaskWaitingText(scopedTask);
  result.scopeOverlapStatusEn = taskStatusLine(scopedTask).text;
  result;
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node_script(script)
        self.assertEqual(res["quotaSameDay"], "排队：win-agy 额度用完，约 14:30 恢复")
        self.assertEqual(res["quotaNextDay"], "排队：win-agy 额度用完，约 12-08 09:05 恢复")
        self.assertEqual(res["backoff"], "排队：退避等待，约 14:30 重试")
        self.assertEqual(res["deps"], "排队：等 t-abc 合入")
        self.assertEqual(res["blockedDeps"], "排队：等 t-a、t-b 合入")
        self.assertEqual(res["scopeOverlap"], "排队：等待 t-earlier 完成（修改范围重叠）")
        self.assertEqual(res["scopeOverlapStatus"], res["scopeOverlap"])
        self.assertEqual(res["scopeOverlapEn"], "Queued: waiting for t-earlier to finish (overlapping change scope)")
        self.assertEqual(res["scopeOverlapStatusEn"], res["scopeOverlapEn"])
        self.assertEqual(res["busy"], "排队：agy-a 正在忙")
        self.assertEqual(res["offline"], "排队：win-agy 离线")
        self.assertEqual(res["runningIgnored"], "")

    def test_dag_matrix_swimlane_and_task_inspector_render_waiting_reason(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

function makeEl() {{
  return {{
    innerHTML: "",
    textContent: "",
    dataset: {{}},
    classList: {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }},
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }};
}}

const els = {{
  "run-list-body": makeEl(),
  "run-detail-body": makeEl(),
  "run-dag-container": makeEl(),
  "task-drawer": makeEl(),
  "task-drawer-backdrop": makeEl(),
  "task-drawer-content": makeEl(),
}};

const ctx = {{
  document: {{
    getElementById: (id) => els[id] || (els[id] = makeEl()),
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
  URLSearchParams,
  clearInterval: () => {{}},
  setInterval: () => 0,
  clearTimeout: () => {{}},
  setTimeout: () => 0,
  taskDiffState: {{ key: null }},
  resetTaskDiffState: () => {{}},
  renderTaskDiffCardHtml: () => "",
  bindTaskDiffCard: () => {{}},
  verificationCommandRowHtml: () => "",
  bindVerificationCommandList: () => {{}},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(TASK_STATUS_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(TASK_DRAWER_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(DAG_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(RUN_MODE_JS))}, "utf8"), ctx);

const out = vm.runInContext(`
  appState.data = {{
    active_canvas_id: "c1",
    canvases: [{{ id: "c1", name: "Main", cards: [{{ entity_id: "win-agy", kind: "agent" }}], edges: [] }}],
    inventory: {{
      agents: [{{ id: "win-agy", kind: "agent", name: "Win AGY" }}],
      projects: [],
      envs: [],
    }},
  }};
  appState.studioMode = "run";
  appState.live.connected = true;
  appState.live.projectId = "p1";
  appState.live.projects = [{{ project_id: "p1", name: "P1" }}];
  appState.live.mappedRuns = normalizeBrokerRuns({{
    project_id: "p1",
    runs: [{{
      run_id: "r1",
      title: "Run 1",
      goal: "Goal",
      status: "ACTIVE",
      tasks: [
        {{
          task_id: "t-wait",
          title: "Queued task",
          task_type: "IMPLEMENT",
          status: "QUEUED",
          target_agent: "win-agy",
          attempt_no: 1,
          max_retries: 3,
          waiting: {{ reason: "agent_offline", agent_id: "win-agy" }},
        }},
        {{
          task_id: "t-run",
          title: "Running task",
          task_type: "IMPLEMENT",
          status: "RUNNING",
          target_agent: "win-agy",
          attempt_no: 1,
          max_retries: 3,
        }},
      ],
    }}],
  }});
  function getCanvasRuns() {{ return appState.live.mappedRuns; }}
  function findRunAndTask(runId, taskId) {{
    const run = appState.live.mappedRuns.find((r) => r.id === runId);
    const task = run?.tasks?.find((t) => t.id === taskId) || null;
    return {{ run, task }};
  }}

  appState.focusedRunId = "r1";
  appState.runMode.detailView = "list";
  renderRunDetailPane(appState.live.mappedRuns, appState.live.mappedRuns[0]);
  const matrixHtml = document.getElementById("run-detail-body").innerHTML;

  const dagEl = document.getElementById("run-dag-container");
  renderRunDagInto(appState.live.mappedRuns[0], dagEl, getAllInventoryMap());
  const swimlaneHtml = dagEl.innerHTML;

  appState.live.selectedTaskDetail = {{
    taskId: "t-wait",
    fp: "fp1",
    data: {{
      task: {{
        task_id: "t-wait",
        status: "QUEUED",
        target_agent: "win-agy",
        waiting: {{ reason: "agent_busy", agent_id: "win-agy" }},
        spec: {{ objective: {{ summary: "s" }}, verification: {{ commands: [] }} }},
      }},
      attempts: [],
      artifacts: [],
      events: [],
      logs: [],
    }},
  }};
  openTaskDrawer("r1", "t-wait");
  const drawerHtml = document.getElementById("task-drawer-content").innerHTML;

  ({{ matrixHtml, swimlaneHtml, drawerHtml }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node_script(script)
        self.assertIn("排队：win-agy 离线", res["matrixHtml"])
        self.assertIn("pill-waiting", res["matrixHtml"])
        self.assertIn("排队：win-agy 离线", res["swimlaneHtml"])
        self.assertIn("dag-card-waiting", res["swimlaneHtml"])
        self.assertIn("排队：win-agy 正在忙", res["drawerHtml"])
        self.assertIn("task-drawer-banner", res["drawerHtml"])


if __name__ == "__main__":
    unittest.main()
