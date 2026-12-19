"""Tests for F29 Studio 'Open in terminal' buttons (Brain attach & Task session)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import ma_studio

STUDIO_JS = Path(ma_studio.__file__).resolve().parent / "static" / "js"
I18N_JS = STUDIO_JS / "i18n.js"
CORE_JS = STUDIO_JS / "core.js"
LIVE_JS = STUDIO_JS / "live.js"
DAG_JS = STUDIO_JS / "dag.js"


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


def _run_node(snippet: str) -> dict:
    harness = f"""
const fs = require("fs");
const vm = require("vm");

const calls = [];
const toasts = [];
const docListeners = {{}};
const elements = {{}};
let mockFetch = async () => ({{ ok: true, status: 200, json: async () => ({{ command: "", launched: true, reason: "" }}) }});

const ctx = {{
  document: {{
    getElementById: (id) => elements[id] || null,
    addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
    querySelector: () => null,
    querySelectorAll: () => [],
  }},
  fetch: async (url, opts) => {{
    calls.push({{ url, method: opts?.method || "GET", body: opts?.body ? JSON.parse(opts.body) : null }});
    return mockFetch(url, opts);
  }},
  URLSearchParams, Date, Map, Set, Array, Number, Object, JSON, Promise, Error,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
  __calls: calls, __toasts: toasts, __docListeners: docListeners, __elements: elements,
  __setMockFetch: (fn) => {{ mockFetch = fn; }},
}};
vm.createContext(ctx);
for (const file of {json.dumps([str(I18N_JS), str(CORE_JS), str(LIVE_JS), str(DAG_JS)])}) {{
  vm.runInContext(fs.readFileSync(file, "utf8"), ctx);
}}
vm.runInContext(`showToast = (msg, kind = "info") => __toasts.push({{ msg, kind }});`, ctx);

(async () => {{
  const out = await vm.runInContext(`(async () => {{ {snippet} }})()`, ctx);
  process.stdout.write(JSON.stringify(out));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class TerminalButtonsUiTests(unittest.TestCase):
    def test_brain_panel_renders_button_only_when_attach_available_and_posts_only_ids(self) -> None:
        out = _run_node(
            """
            const withAttach = brainIdentityHtml({
              brain_id: "brain-1", managed: true, short_id: "abc12345",
              attach_command: "claude attach abc12345", project_ids: ["p1"],
            });
            const withoutAttach = brainIdentityHtml({
              brain_id: "brain-2", managed: false, short_id: "", project_ids: ["p1"],
            });
            const btn = {
              dataset: { openBrainTerminal: "brain-1" },
              disabled: false,
              closest: (sel) => (sel === "[data-open-brain-terminal]" ? btn : null),
            };
            __setMockFetch(async () => ({
              ok: true, status: 200,
              json: async () => ({ command: "claude attach abc12345", launched: true, reason: "" }),
            }));
            for (const fn of __docListeners.click || []) fn({ target: btn });
            await new Promise((r) => Promise.resolve().then(r));
            await new Promise((r) => Promise.resolve().then(r));

            __setMockFetch(async () => ({
              ok: true, status: 200,
              json: async () => ({ command: "claude attach abc12345", launched: false, reason: "会话在其他节点上" }),
            }));
            await openSessionInTerminal({ brain_id: "brain-1", command: "should-not-be-sent" }, btn);
            return { withAttach, withoutAttach, calls: __calls, toasts: __toasts, btnDisabled: btn.disabled };
            """
        )
        self.assertIn("在终端中打开", out["withAttach"])
        self.assertIn('data-open-brain-terminal="brain-1"', out["withAttach"])
        self.assertIn('data-copy-brain-attach="claude attach abc12345"', out["withAttach"])
        self.assertNotIn("在终端中打开", out["withoutAttach"])
        self.assertEqual(len(out["calls"]), 2)
        for call in out["calls"]:
            self.assertEqual(call["url"], "/api/live/sessions/terminal")
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["body"], {"brain_id": "brain-1", "launch": True})
            self.assertNotIn("command", call["body"])
        self.assertEqual(out["toasts"][0], {"msg": "已在终端中打开", "kind": "success"})
        self.assertEqual(out["toasts"][1], {"msg": "会话在其他节点上", "kind": "warn"})
        self.assertFalse(out["btnDisabled"])

    def test_task_session_button_rendering_payload_and_409_detail(self) -> None:
        out = _run_node(
            """
            const mkEl = () => ({ innerHTML: "", dataset: {}, querySelector: () => null, querySelectorAll: () => [] });
            const run = {
              id: "run-1", color: "#3b82f6",
              tasks: [{ id: "t-1", code: "T1", title: "Demo", status: "ACCEPTED", raw_status: "ACCEPTED", target_agent: "a1", attempt_no: 1 }],
            };
            appState.live.projectId = "proj-1";
            appState.live.runs = [run];
            getActiveSessionTaskRef = () => ({ runId: "run-1", taskId: "t-1" });
            findRunAndTask = () => ({ run, task: run.tasks[0] });
            bindVerificationCommandList = () => {};

            const renderWith = (sessionId) => {
              const titleEl = mkEl(), ctrlEl = mkEl(), bodyEl = mkEl();
              const clickHandlers = [];
              const termBtn = { disabled: false, addEventListener: (ev, fn) => { if (ev === "click") clickHandlers.push(fn); } };
              __elements["btn-session-open-terminal"] = sessionId ? termBtn : null;
              appState.live.selectedTaskDetail = {
                taskId: "t-1", fp: sessionId || "none",
                data: {
                  task: { id: "t-1", spec: {} },
                  attempts: [{ attempt_no: 1, status: "SUCCESS", report: sessionId ? { session_id: sessionId, summary: "ok" } : { summary: "ok" } }],
                  events: [], logs: [],
                },
              };
              renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, new Map());
              return { html: bodyEl.innerHTML, clickHandlers };
            };

            const withoutSession = renderWith("");
            const withSession = renderWith("sess-abcdef123456");

            __setMockFetch(async () => ({
              ok: true, status: 200,
              json: async () => ({ command: "claude --resume sess-abcdef123456", launched: false, reason: "缺少 wt.exe" }),
            }));
            for (const fn of withSession.clickHandlers) fn();
            await new Promise((r) => Promise.resolve().then(r));
            await new Promise((r) => Promise.resolve().then(r));

            __setMockFetch(async () => ({
              ok: false, status: 409,
              json: async () => ({ detail: "Task 't-1' attempt #1 recorded no CLI session" }),
            }));
            await openSessionInTerminal({ project_id: "proj-1", task_id: "t-1", command: "forbidden" });
            return { withoutHtml: withoutSession.html, withHtml: withSession.html, calls: __calls, toasts: __toasts };
            """
        )
        self.assertNotIn("在终端中打开会话", out["withoutHtml"])
        self.assertIn("在终端中打开会话", out["withHtml"])
        self.assertIn('id="btn-session-open-terminal"', out["withHtml"])
        self.assertEqual(len(out["calls"]), 2)
        for call in out["calls"]:
            self.assertEqual(call["url"], "/api/live/sessions/terminal")
            self.assertEqual(call["body"], {"project_id": "proj-1", "task_id": "t-1", "launch": True})
            self.assertNotIn("command", call["body"])
        self.assertEqual(out["toasts"][0], {"msg": "缺少 wt.exe", "kind": "warn"})
        self.assertEqual(out["toasts"][1], {"msg": "Task 't-1' attempt #1 recorded no CLI session", "kind": "error"})


if __name__ == "__main__":
    unittest.main()
