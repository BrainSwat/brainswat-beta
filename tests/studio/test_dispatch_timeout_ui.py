"""B57: dispatch dialog execution timeout field, range validation, default hint & payload."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio

from test_chat_quota_ui import NODE_BIN
from test_node_hub_duplicate_names import _extract_function

STATIC = Path(ma_studio.__file__).resolve().parent / "static"


class DispatchTimeoutStaticTests(unittest.TestCase):
    def test_dialog_has_timeout_field_and_distinguishes_from_verify_timeout(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for element_id in ("dm-timeout-min", "dm-timeout-hint", "dm-timeout-error"):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("执行时限（分钟", html)
        self.assertIn("验证命令", html)
        self.assertIn("写代码并跑全部测试的大任务建议放宽时限", html)
        self.assertIn("超时的尝试会从上次未完成的改动继续", html)
        self.assertIn("留空 = 项目默认", html)


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class DispatchTimeoutBehaviorTests(unittest.TestCase):
    def _run_submit(self, timeout_min: str) -> dict:
        i18n_js = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
        live_task_js = (STATIC / "js" / "live-task.js").read_text(encoding="utf-8")
        dispatch_js = (STATIC / "js" / "dispatch-modal.js").read_text(encoding="utf-8")
        script = f"""
const appState = {{ live: {{ projects: [], workers: [], mappedRuns: [] }} }};

const mkClassList = () => ({{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }});
const elements = {{
  "dm-prompt": {{ value: "Implement feature\\nWrite code and run full test suite" }},
  "dm-task-type": {{ value: "IMPLEMENT" }},
  "dm-sandbox": {{ value: "workspace-write" }},
  "dm-depends-on": {{ value: "" }},
  "dm-review-task": {{ value: "" }},
  "dm-review-head": {{ value: "" }},
  "dm-scope-paths": {{ value: "" }},
  "dm-timeout-min": {{ value: {json.dumps(timeout_min)} }},
  "dm-timeout-error": {{ textContent: "" }},
  "dm-error": {{ textContent: "", classList: mkClassList() }},
  "btn-submit-dispatch": {{ disabled: false }},
  "dispatch-modal": {{ classList: mkClassList() }},
  "dm-verify-list": {{
    children: [
      {{
        classList: {{ contains: (c) => c === "post-merge-command" }},
        dataset: {{ commandIndex: "" }},
        querySelector: (sel) => {{
          if (sel === "[name=name]") return {{ value: "pytest" }};
          if (sel === "[name=cmd]") return {{ value: "python -m pytest -q" }};
          if (sel === "[name=timeout_sec]") return {{ value: "300" }};
          return null;
        }},
      }},
    ],
  }},
  "dm-verify-error": {{ textContent: "" }},
  "dm-allow-empty-verify": {{ checked: false }},
}};

const document = {{ getElementById: (id) => elements[id] || null, querySelector: () => null }};
const toasts = [];
const requests = [];
const showToast = (msg, level) => toasts.push({{ msg, level }});
const refreshLiveSnapshot = async () => {{}};
const renderAll = () => {{}};
const apiFetch = async (url, opts) => {{
  requests.push({{ url, payload: JSON.parse(opts.body) }});
  return {{ task: {{ task_id: "t-123" }}, dag: {{}} }};
}};

{i18n_js}
setLang("zh", {{ persist: false, rerender: false }});
{live_task_js}
{dispatch_js}

_dispatchState.targetRun = {{ id: "run-1", code: "R1", title: "Run 1", tasks: [] }};
_dispatchState.assigneeType = "agent";
_dispatchState.selectedAgentId = "local-agy-1";
_dispatchState.mode = "dispatch";

(async () => {{
  await submitDispatchModal();
  console.log(JSON.stringify({{
    requests,
    toasts,
    timeoutError: elements["dm-timeout-error"].textContent,
  }}));
}})();
"""
        proc = subprocess.run([NODE_BIN], input=script, capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def _run_open_modal(self, default_timeout_sec: int | None) -> dict:
        i18n_js = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
        live_task_js = (STATIC / "js" / "live-task.js").read_text(encoding="utf-8")
        dispatch_js = (STATIC / "js" / "dispatch-modal.js").read_text(encoding="utf-8")
        project = {"project_id": "proj-1", "config": {"default_verification_commands": []}}
        if default_timeout_sec is not None:
            project["config"]["guardrails"] = {"default_task_timeout_sec": default_timeout_sec}
        script = f"""
const appState = {{
  live: {{
    projectId: "proj-1",
    projects: [{json.dumps(project)}],
    workers: [{{ agent_id: "local-agy-1", executor_type: "agy", health: "READY", node_id: "n1" }}],
    mappedRuns: [],
  }},
}};

const mkEl = () => ({{
  value: "",
  placeholder: "",
  textContent: "",
  innerHTML: "",
  checked: false,
  disabled: false,
  open: false,
  dataset: {{}},
  children: [],
  classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains: () => false }},
  setAttribute() {{}},
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {{}},
  focus() {{}},
}});
const elements = {{}};
const document = {{
  getElementById: (id) => (elements[id] ||= mkEl()),
  querySelector: () => null,
}};
elements["dm-timeout-min"] = mkEl();
elements["dm-timeout-min"].value = "45";
elements["dm-timeout-error"] = mkEl();
elements["dm-timeout-error"].textContent = "stale error";

const esc = (s) => String(s ?? "");
const healthText = (h) => h;
const getCanvasLiveProjectId = () => "proj-1";
const getActiveCanvas = () => null;
const getCanvasAgentsOnActive = () => [];
const getAllInventoryMap = () => new Map();

{i18n_js}
setLang("zh", {{ persist: false, rerender: false }});
{live_task_js}
{dispatch_js}

openDispatchModal({{ run: {{ id: "run-1", code: "R1", title: "Batch 1", tasks: [] }} }});
console.log(JSON.stringify({{
  value: elements["dm-timeout-min"].value,
  placeholder: elements["dm-timeout-min"].placeholder,
  hint: elements["dm-timeout-hint"].textContent,
  error: elements["dm-timeout-error"].textContent,
}}));
"""
        proc = subprocess.run([NODE_BIN], input=script, capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_blank_timeout_omits_execution_limits(self) -> None:
        res = self._run_submit("")
        self.assertEqual(len(res["requests"]), 1)
        payload = res["requests"][0]["payload"]
        self.assertNotIn("execution_limits", payload)
        self.assertEqual(res["timeoutError"], "")

    def test_valid_timeout_sends_seconds_in_execution_limits(self) -> None:
        for minutes, expected_sec in (("1", 60), ("30", 1800), ("120", 7200)):
            with self.subTest(minutes=minutes):
                res = self._run_submit(minutes)
                self.assertEqual(len(res["requests"]), 1)
                self.assertEqual(res["requests"][0]["payload"]["execution_limits"], {"timeout_sec": expected_sec})
                self.assertEqual(res["timeoutError"], "")

    def test_out_of_range_or_invalid_timeout_blocks_submit_with_chinese_error(self) -> None:
        for bad in ("0", "-5", "121", "1.5", "abc"):
            with self.subTest(bad=bad):
                res = self._run_submit(bad)
                self.assertEqual(res["requests"], [])
                self.assertIn("60–7200", res["timeoutError"])
                self.assertTrue(any(t["level"] == "warn" and "执行时限" in t["msg"] for t in res["toasts"]))

    def test_open_modal_shows_project_default_when_available_and_fallback_otherwise(self) -> None:
        with_default = self._run_open_modal(1800)
        self.assertEqual(with_default["value"], "")
        self.assertEqual(with_default["error"], "")
        self.assertIn("30 分钟", with_default["placeholder"])
        self.assertIn("1800 秒", with_default["hint"])

        without_default = self._run_open_modal(None)
        self.assertEqual(without_default["placeholder"], "留空 = 项目默认")
        self.assertIn("留空 = 项目默认", without_default["hint"])
        self.assertNotIn("项目默认（", without_default["hint"])
        self.assertNotIn("30 分钟", without_default["hint"])


if __name__ == "__main__":
    unittest.main()
