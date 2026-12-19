"""Studio frontend tests for B59: off-canvas agent lanes and vertical stacking in DAG swimlanes."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
I18N_JS = STUDIO_STATIC / "js" / "i18n.js"
CORE_JS = STUDIO_STATIC / "js" / "core.js"
LIVE_JS = STUDIO_STATIC / "js" / "live.js"
DAG_JS = STUDIO_STATIC / "js" / "dag.js"

CARD_W = 192
CARD_H = 52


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


def _extract_rows(html: str) -> list[dict]:
    """Parse rendered swimlane rows and their card coordinates from HTML."""
    rows: list[dict] = []
    parts = html.split('<div class="swimlane-row')
    header_pattern = re.compile(
        r'^(?P<cls>[^"]*)" style="min-height:(?P<row_h>\d+)px" '
        r'data-lane-id="(?P<lane_id>[^"]+)"(?P<off> data-lane-offcanvas="true")?>\s*'
        r'<div class="swimlane-agent-label"(?P<label_attr>[^>]*)>(?P<label_body>.*?)</div>\s*'
        r'<div class="swimlane-cells" style="min-width:\d+px; min-height:(?P<cells_h>\d+)px">(?P<cells_body>.*)',
        re.S,
    )
    card_pattern = re.compile(
        r'<div class="dag-task-card[^"]*"\s+'
        r'style="left:(?P<x>\d+)px; top:(?P<y>\d+)px;[^"]*"\s+'
        r'data-dag-run="[^"]+"\s+'
        r'data-dag-task="(?P<task_id>[^"]+)"',
        re.S,
    )
    for chunk in parts[1:]:
        m = header_pattern.match(chunk)
        assert m is not None, f"Failed to parse swimlane row chunk: {chunk[:200]}"
        cards = {}
        for cm in card_pattern.finditer(m.group("cells_body")):
            cards[cm.group("task_id")] = {"x": int(cm.group("x")), "y": int(cm.group("y"))}
        rows.append(
            {
                "lane_id": m.group("lane_id"),
                "is_offcanvas": bool(m.group("off")) and "is-offcanvas" in m.group("cls"),
                "row_height": int(m.group("row_h")),
                "cells_height": int(m.group("cells_h")),
                "label_attr": m.group("label_attr"),
                "label_body": m.group("label_body"),
                "cards": cards,
            }
        )
    return rows


def _rects_overlap(a: dict, b: dict) -> bool:
    return not (
        a["x"] + CARD_W <= b["x"]
        or b["x"] + CARD_W <= a["x"]
        or a["y"] + CARD_H <= b["y"]
        or b["y"] + CARD_H <= a["y"]
    )


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class DagSwimlaneLayoutUiTests(unittest.TestCase):
    def _render_dag(self, snapshot: dict, canvas_cards: list[dict], inventory_agents: list[dict]) -> str:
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

const dagEl = makeEl();
const ctx = {{
  document: {{
    getElementById: () => makeEl(),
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
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(DAG_JS))}, "utf8"), ctx);

ctx._testSnapshot = {json.dumps(snapshot)};
ctx._testCards = {json.dumps(canvas_cards)};
ctx._testAgents = {json.dumps(inventory_agents)};
ctx._dagEl = dagEl;

const html = vm.runInContext(`
  appState.data = {{
    active_canvas_id: "c1",
    canvases: [{{ id: "c1", name: "Main", cards: _testCards, edges: [] }}],
    inventory: {{
      agents: _testAgents,
      projects: [],
      envs: [],
    }},
  }};
  appState.studioMode = "run";
  appState.live.connected = true;
  appState.live.projectId = "p1";
  appState.live.mappedRuns = normalizeBrokerRuns(_testSnapshot);
  renderRunDagInto(appState.live.mappedRuns[0], _dagEl, getAllInventoryMap());
  _dagEl.innerHTML;
`, ctx);
process.stdout.write(JSON.stringify({{ html }}));
"""
        return _run_node_script(script)["html"]

    def test_offcanvas_agent_gets_dedicated_lane_with_label_and_tag(self) -> None:
        html = self._render_dag(
            snapshot={
                "project_id": "p1",
                "runs": [
                    {
                        "run_id": "r1",
                        "title": "Run 1",
                        "goal": "Goal",
                        "status": "ACTIVE",
                        "tasks": [
                            {
                                "task_id": "t-on",
                                "title": "On-canvas task",
                                "task_type": "IMPLEMENT",
                                "status": "RUNNING",
                                "target_agent": "win-agy",
                                "attempt_no": 1,
                                "depends_on": [],
                            },
                            {
                                "task_id": "t-off",
                                "title": "Off-canvas task",
                                "task_type": "IMPLEMENT",
                                "status": "QUEUED",
                                "target_agent": "remote-codex",
                                "attempt_no": 1,
                                "depends_on": [],
                            },
                            {
                                "task_id": "t-inv-off",
                                "title": "Inventory-only agent task",
                                "task_type": "REVIEW",
                                "status": "BLOCKED_DEPS",
                                "target_agent": "inv-claude",
                                "attempt_no": 1,
                                "depends_on": ["t-on"],
                            },
                        ],
                    }
                ],
            },
            canvas_cards=[{"entity_id": "win-agy", "kind": "agent"}],
            inventory_agents=[
                {"id": "win-agy", "kind": "agent", "name": "Win AGY"},
                {"id": "inv-claude", "kind": "agent", "name": "Inventory Claude"},
            ],
        )

        rows = _extract_rows(html)
        self.assertEqual([r["lane_id"] for r in rows], ["win-agy", "remote-codex", "inv-claude"])

        on_row, off_row, inv_off_row = rows
        self.assertFalse(on_row["is_offcanvas"])
        self.assertIn('data-lane-agent="win-agy"', on_row["label_attr"])
        self.assertIn("Win AGY", on_row["label_body"])
        self.assertNotIn("不在画布上", on_row["label_body"])
        self.assertEqual(set(on_row["cards"].keys()), {"t-on"})

        self.assertTrue(off_row["is_offcanvas"])
        self.assertNotIn("data-lane-agent", off_row["label_attr"])
        self.assertIn("remote-codex", off_row["label_body"])
        self.assertIn("不在画布上", off_row["label_body"])
        self.assertEqual(set(off_row["cards"].keys()), {"t-off"})

        self.assertTrue(inv_off_row["is_offcanvas"])
        self.assertNotIn("data-lane-agent", inv_off_row["label_attr"])
        self.assertIn("inv-claude", inv_off_row["label_body"])
        self.assertIn("不在画布上", inv_off_row["label_body"])
        self.assertEqual(set(inv_off_row["cards"].keys()), {"t-inv-off"})

    def test_multiple_cards_in_same_cell_stack_vertically_without_overlap(self) -> None:
        html = self._render_dag(
            snapshot={
                "project_id": "p1",
                "runs": [
                    {
                        "run_id": "r1",
                        "title": "Run 1",
                        "goal": "Goal",
                        "status": "ACTIVE",
                        "tasks": [
                            {
                                "task_id": "t-a",
                                "title": "Layer 0 first",
                                "task_type": "IMPLEMENT",
                                "status": "ACCEPTED",
                                "target_agent": "win-agy",
                                "attempt_no": 1,
                                "depends_on": [],
                            },
                            {
                                "task_id": "t-b",
                                "title": "Layer 0 second",
                                "task_type": "IMPLEMENT",
                                "status": "RUNNING",
                                "target_agent": "win-agy",
                                "attempt_no": 1,
                                "depends_on": [],
                            },
                            {
                                "task_id": "t-c",
                                "title": "Layer 1 dependent",
                                "task_type": "IMPLEMENT",
                                "status": "BLOCKED_DEPS",
                                "target_agent": "win-agy",
                                "attempt_no": 1,
                                "depends_on": ["t-a"],
                            },
                            {
                                "task_id": "t-off",
                                "title": "Single-slot off-canvas task",
                                "task_type": "REVIEW",
                                "status": "QUEUED",
                                "target_agent": "other-agent",
                                "attempt_no": 1,
                                "depends_on": ["t-c"],
                            },
                        ],
                    }
                ],
            },
            canvas_cards=[{"entity_id": "win-agy", "kind": "agent"}],
            inventory_agents=[{"id": "win-agy", "kind": "agent", "name": "Win AGY"}],
        )

        rows = _extract_rows(html)
        self.assertEqual([r["lane_id"] for r in rows], ["win-agy", "other-agent"])

        stacked_row, single_row = rows
        self.assertEqual(set(stacked_row["cards"].keys()), {"t-a", "t-b", "t-c"})
        a, b, c = stacked_row["cards"]["t-a"], stacked_row["cards"]["t-b"], stacked_row["cards"]["t-c"]

        # Same cell (layer 0): same x, stacked vertically with no overlap
        self.assertEqual(a["x"], b["x"])
        self.assertGreaterEqual(b["y"] - a["y"], CARD_H)
        self.assertFalse(_rects_overlap(a, b))

        # Next stage (layer 1): strictly to the right of layer 0, no overlap with either card
        self.assertGreaterEqual(c["x"], a["x"] + CARD_W)
        self.assertFalse(_rects_overlap(a, c))
        self.assertFalse(_rects_overlap(b, c))

        # Row height grows with stacked cards and exceeds single-card row height
        self.assertGreater(stacked_row["row_height"], single_row["row_height"])
        self.assertEqual(stacked_row["row_height"], stacked_row["cells_height"])
        self.assertGreaterEqual(stacked_row["row_height"], b["y"] + CARD_H)

        # SVG canvas height matches the sum of dynamic lane heights
        svg_match = re.search(r'<svg class="swimlane-svg" width="\d+" height="(\d+)">', html)
        self.assertIsNotNone(svg_match)
        self.assertEqual(int(svg_match.group(1)), stacked_row["row_height"] + single_row["row_height"])


if __name__ == "__main__":
    unittest.main()
