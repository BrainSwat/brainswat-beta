"""Tests for U31 (discard empty run on task modal cancel) and U33 (card auto-placement spacing & columns)."""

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
CANVAS_JS = JS_DIR / "canvas.js"
DISPATCH_MODAL_JS = JS_DIR / "dispatch-modal.js"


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


def _dispatch_harness_js() -> str:
    return f"""
const fs = require("fs");
const vm = require("vm");

const elements = new Map();
function makeEl(id, init = {{}}) {{
  if (!elements.has(id)) {{
    const classes = new Set(init.classes || []);
    elements.set(id, {{
      id,
      innerHTML: "",
      textContent: "",
      value: init.value || "",
      checked: Boolean(init.checked),
      disabled: false,
      open: false,
      dataset: {{}},
      children: [],
      classList: {{
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        toggle: (c, force) => (force === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (force ? classes.add(c) : classes.delete(c))),
        contains: (c) => classes.has(c),
      }},
      setAttribute: () => {{}},
      addEventListener: () => {{}},
      querySelector: () => null,
      querySelectorAll: () => [],
      focus: () => {{}},
    }});
  }}
  return elements.get(id);
}}

const apiCalls = [];
const toastCalls = [];
let refreshCount = 0;

const ctx = {{
  document: {{
    getElementById: (id) => makeEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  window: {{ addEventListener: () => {{}} }},
  CSS: {{ escape: (s) => String(s) }},
  encodeURIComponent,
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  JSON,
  Boolean,
  Error,
  __failTaskPost: false,
  __apiCalls: apiCalls,
  __toastCalls: toastCalls,
  __getRefreshCount: () => refreshCount,
  apiFetch: async (url, opts = {{}}) => {{
    apiCalls.push({{ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null }});
    if (url === "/api/live/runs" && opts.method === "POST") {{
      return {{ run: {{ run_id: "run-new-1", title: "测试空批次", owner_brain_id: null }} }};
    }}
    if (url.endsWith("/tasks") && opts.method === "POST") {{
      if (ctx.__failTaskPost) throw new Error("backend rejected task");
      return {{ task: {{ task_id: "task-1" }} }};
    }}
    return {{ ok: true }};
  }},
  saveNow: async () => {{}},
  refreshLiveSnapshot: async () => {{
    refreshCount += 1;
  }},
  renderAll: () => {{}},
  showToast: (msg, level) => {{
    toastCalls.push({{ msg, level }});
  }},
  getCanvasLiveProjectId: () => "proj-1",
  getCanvasAgentsOnActive: () => [],
  getLiveProjectDefaultVerificationCommands: () => [{{ name: "unit", cmd: "pytest -q" }}],
  verificationCommandRowHtml: () => "<div></div>",
  bindVerificationCommandList: () => {{}},
  collectVerificationCommands: () => ({{ commands: [{{ name: "unit", cmd: "pytest -q" }}], error: "" }}),
  healthText: (h) => h || "ok",
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(DISPATCH_MODAL_JS))}, "utf8"), ctx);
vm.runInContext(`
  showToast = (msg, level) => {{
    __toastCalls.push({{ msg, level }});
  }};
  apiFetch = async (url, opts = {{}}) => {{
    __apiCalls.push({{ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null }});
    if (url === "/api/live/runs" && opts.method === "POST") {{
      return {{ run: {{ run_id: "run-new-1", title: "测试空批次", owner_brain_id: null }} }};
    }}
    if (url.endsWith("/tasks") && opts.method === "POST") {{
      if (__failTaskPost) throw new Error("backend rejected task");
      return {{ task: {{ task_id: "task-1" }} }};
    }}
    return {{ ok: true }};
  }};
  saveNow = async () => {{}};
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{ agents: [], projects: [], envs: [] }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  appState.live.workers = [{{ agent_id: "worker-1", executor_type: "mock", health: "READY", node_id: "n1" }}];
  appState.live.mappedRuns = [];
  appState.live.includeArchived = false;
  appState.focusedRunId = null;
`, ctx);
"""


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class LiveTaskCancelDiscardTests(unittest.TestCase):
    """U31: one-step dispatch never leaves behind an empty run on cancel or failed task dispatch."""

    def test_cancel_before_submit_never_creates_empty_run(self) -> None:
        script = (
            _dispatch_harness_js()
            + """
vm.runInContext(`
  globalThis.__run = async () => {
    openDispatchModal();
    document.getElementById("dm-prompt").value = "测试空批次\\\\n取消不留空批次";
    closeDispatchModal();
    return {
      apiCalls: __apiCalls,
      modalHidden: document.getElementById("dispatch-modal").classList.contains("hidden"),
    };
  };
`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
        )
        res = _run_node_script(script)
        self.assertEqual(res["apiCalls"], [])
        self.assertTrue(res["modalHidden"])

    def test_failed_task_dispatch_after_run_creation_cancels_and_archives_empty_run(self) -> None:
        script = (
            _dispatch_harness_js()
            + """
vm.runInContext(`
  globalThis.__run = async () => {
    __failTaskPost = true;
    openDispatchModal();
    document.getElementById("dm-prompt").value = "测试失败回滚\\\\n任务派发失败应撤掉空批次";
    await submitDispatchModal();
    return {
      apiCalls: __apiCalls,
      errorText: document.getElementById("dm-error").textContent,
      modalHidden: document.getElementById("dispatch-modal").classList.contains("hidden"),
    };
  };
`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
        )
        res = _run_node_script(script)
        urls = [c["url"] for c in res["apiCalls"]]
        self.assertEqual(
            urls,
            [
                "/api/live/runs",
                "/api/live/runs/run-new-1/tasks",
                "/api/live/runs/run-new-1/cancel",
                "/api/live/runs/run-new-1/archive",
            ],
        )
        self.assertEqual(res["apiCalls"][3]["body"], {"archived": True})
        self.assertIn("backend rejected task", res["errorText"])
        self.assertFalse(res["modalHidden"])

    def test_successful_dispatch_does_not_cancel_run(self) -> None:
        script = (
            _dispatch_harness_js()
            + """
vm.runInContext(`
  globalThis.__run = async () => {
    openDispatchModal({ run: { id: "run-ok-1", code: "run-ok-1", title: "已派发批次", tasks: [] } });
    document.getElementById("dm-prompt").value = "首个任务标题\\\\n执行任务";
    await submitDispatchModal();
    return {
      apiCalls: __apiCalls,
      modalHidden: document.getElementById("dispatch-modal").classList.contains("hidden"),
    };
  };
`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
        )
        res = _run_node_script(script)
        self.assertEqual([c["url"] for c in res["apiCalls"]], ["/api/live/runs/run-ok-1/tasks"])
        self.assertTrue(res["modalHidden"])

    def test_failed_dispatch_into_existing_run_never_cancels_existing_run(self) -> None:
        script = (
            _dispatch_harness_js()
            + """
vm.runInContext(`
  globalThis.__run = async () => {
    __failTaskPost = true;
    openDispatchModal({ run: { id: "run-existing", code: "run-existing", title: "已有批次", tasks: [] } });
    document.getElementById("dm-prompt").value = "已有批次新任务\\\\n详细说明";
    await submitDispatchModal();
    return {
      apiCalls: __apiCalls,
    };
  };
`, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
        )
        res = _run_node_script(script)
        self.assertEqual([c["url"] for c in res["apiCalls"]], ["/api/live/runs/run-existing/tasks"])


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class CardPlacementUiTests(unittest.TestCase):
    """U33: placeCardOnCanvas spacing constants (120px/80px) and kind-based column layout."""

    def _run_placement_scenario(self, body_js: str, viewport_w: int = 1200, viewport_h: int = 720) -> dict:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const CARD_W = 268;
const CARD_H = 120;

const ctx = {{
  document: {{
    getElementById: (id) => {{
      if (id === "canvas-viewport") {{
        return {{ clientWidth: {viewport_w}, clientHeight: {viewport_h} }};
      }}
      return null;
    }},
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
  Object,
  process,
  renderCanvas: () => {{}},
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CANVAS_JS))}, "utf8"), ctx);
vm.runInContext(`
  globalThis.getCardGeometryMap = () => {{
    const m = new Map();
    const canvas = appState.data.canvases[0];
    for (const c of canvas.cards) {{
      m.set(c.entity_id, {{ x: c.x, y: c.y, w: {268}, h: {120} }});
    }}
    return m;
  }};
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{ agents: [], projects: [], envs: [] }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  appState.pan = {{ x: 0, y: 0 }};
  appState.zoom = 1;
  const canvas = appState.data.canvases[0];
  {body_js}
`, ctx);
"""
        return _run_node_script(script)

    def test_spacing_constants_and_kind_column_layout(self) -> None:
        res = self._run_placement_scenario(
            """
            placeCardOnCanvas(canvas, "agent-brain", "agent");
            placeCardOnCanvas(canvas, "agent-worker", "agent");
            placeCardOnCanvas(canvas, "proj-main", "project");
            placeCardOnCanvas(canvas, "env-prod", "env");
            process.stdout.write(JSON.stringify({
              gapX: CARD_PLACE_GAP_X,
              gapY: CARD_PLACE_GAP_Y,
              cards: canvas.cards,
              pan: appState.pan,
              zoom: appState.zoom,
            }));
            """
        )
        self.assertEqual(res["gapX"], 120)
        self.assertEqual(res["gapY"], 80)

        by_id = {c["entity_id"]: c for c in res["cards"]}
        brain = by_id["agent-brain"]
        worker = by_id["agent-worker"]
        proj = by_id["proj-main"]
        env = by_id["env-prod"]

        # Agents stacked in left column with >= 80px vertical gap.
        self.assertEqual(brain["x"], worker["x"])
        self.assertGreaterEqual(worker["y"] - (brain["y"] + 120), 80)

        # Project placed in right column with >= 120px horizontal gap from agents.
        self.assertGreaterEqual(proj["x"] - (brain["x"] + 268), 120)

        # Env placed below project in the same right column with >= 80px vertical gap.
        self.assertEqual(env["x"], proj["x"])
        self.assertGreaterEqual(env["y"] - (proj["y"] + 120), 80)

        # Every card stays within the visible 1200x720 viewport without panning/zooming.
        for c in res["cards"]:
            self.assertGreaterEqual(c["x"], 10)
            self.assertLessEqual(c["x"] + 268, 1200)
            self.assertGreaterEqual(c["y"], 10)
            self.assertLessEqual(c["y"] + 120, 720)
        self.assertEqual(res["pan"], {"x": 0, "y": 0})
        self.assertEqual(res["zoom"], 1)

    def test_env_placed_before_project_leaves_room_for_project_above(self) -> None:
        res = self._run_placement_scenario(
            """
            placeCardOnCanvas(canvas, "agent-1", "agent");
            placeCardOnCanvas(canvas, "env-1", "env");
            placeCardOnCanvas(canvas, "proj-1", "project");
            process.stdout.write(JSON.stringify({ cards: canvas.cards }));
            """
        )
        by_id = {c["entity_id"]: c for c in res["cards"]}
        agent = by_id["agent-1"]
        env = by_id["env-1"]
        proj = by_id["proj-1"]

        self.assertGreaterEqual(proj["x"] - (agent["x"] + 268), 120)
        self.assertEqual(env["x"], proj["x"])
        self.assertGreaterEqual(env["y"] - (proj["y"] + 120), 80)

    def test_overflow_extends_layout_with_horizontal_gap_and_pans_into_view(self) -> None:
        res = self._run_placement_scenario(
            """
            placeCardOnCanvas(canvas, "agent-1", "agent");
            placeCardOnCanvas(canvas, "proj-1", "project");
            process.stdout.write(JSON.stringify({
              cards: canvas.cards,
              pan: appState.pan,
              zoom: appState.zoom,
            }));
            """,
            viewport_w=500,
            viewport_h=220,
        )
        by_id = {c["entity_id"]: c for c in res["cards"]}
        agent = by_id["agent-1"]
        proj = by_id["proj-1"]

        # Viewport cannot fit two cards with 120px/80px gaps, so second card extends right with >= 120px gap.
        self.assertGreaterEqual(proj["x"] - (agent["x"] + 268), 120)
        # Viewport panned to bring the overflow card into view.
        self.assertLess(res["pan"]["x"], 0)


if __name__ == "__main__":
    unittest.main()
