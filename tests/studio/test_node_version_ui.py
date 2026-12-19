"""B82: node cards show the Worker's version and build, and flag a version that differs from the Broker's."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
VERSION_KEYS = (
    "nh.version.pill",
    "nh.version.build",
    "nh.version.unknown",
    "nh.version.unknownTitle",
    "nh.version.outdated",
    "nh.version.outdatedTitle",
)


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class NodeVersionStaticTests(unittest.TestCase):
    def test_version_keys_have_zh_and_en_entries(self) -> None:
        source = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        for key in VERSION_KEYS:
            match = re.search(r'"' + re.escape(key) + r'":\s*\["([^"]+)",\s*"([^"]+)"\]', source)
            self.assertIsNotNone(match, f"missing zh/en pair for {key}")
            self.assertTrue(match.group(1).strip() and match.group(2).strip())

    def test_infra_worker_card_and_node_hub_render_the_version_pill(self) -> None:
        infra = (JS_DIR / "infra.js").read_text(encoding="utf-8")
        node_hub = (JS_DIR / "node-hub.js").read_text(encoding="utf-8")
        self.assertIn("nodeVersionPillHtml(h.nhNode)", infra)
        self.assertIn("nodeVersionPillHtml(selectedNode)", node_hub)
        self.assertIn("res.broker_version", node_hub)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class NodeVersionPillTests(unittest.TestCase):
    def test_executor_card_shows_reported_cli_version(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "node-hub.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const el = {{ classList: {{ toggle() {{}} }}, addEventListener() {{}} }};
const ctx = {{
  document: {{ getElementById: () => el, addEventListener() {{}} }},
  isWorkerPlacedOnCanvas: () => false,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const out = vm.runInContext(`
  appState.nodeHub.tab = "executors";
  appState.nodeHub.nodes = [{{
    node_id: "desk",
    executors: [{{ agent_id: "codex-1", executor_type: "codex", cli_version: "codex-cli <1.2.3>" }}],
    configured_executors: [{{ agent_id: "codex-1", executor_type: "codex" }}],
  }}];
  const body = {{ querySelectorAll: () => [] }};
  renderNodeHubBody(body);
  const withVersion = body.innerHTML;
  delete appState.nodeHub.nodes[0].executors[0].cli_version;
  renderNodeHubBody(body);
  ({{ withVersion, withoutVersion: body.innerHTML }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        self.assertIn("codex-cli &lt;1.2.3&gt;", res["withVersion"])
        self.assertNotIn("codex-cli", res["withoutVersion"])

    def test_version_pill_current_outdated_and_unknown_in_zh_and_en(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "node-hub.js")]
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
  appState.nodeHub.brokerVersion = "0.4.0";
  appState.nodeHub.brokerBuild = "1111222233334444";
  const current = {{ worker_version: "0.4.0", worker_build: "1111222233334444aaaa", version_status: "current" }};
  const outdated = {{ worker_version: "0.4.0", worker_build: "9999888877776666", version_status: "outdated" }};
  const legacy = {{ node_status: "ONLINE" }};
  const render = () => ({{
    current: nodeVersionPillHtml(current),
    outdated: nodeVersionPillHtml(outdated),
    legacy: nodeVersionPillHtml(legacy),
    missing: nodeVersionPillHtml(null),
    outdatedInfo: nodeVersionInfo(outdated),
  }});
  setLang("zh", {{ persist: false }});
  const zh = render();
  setLang("en", {{ persist: false }});
  const en = render();
  ({{ zh, en }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        zh, en = res["zh"], res["en"]

        self.assertIn("版本 0.4.0 · 构建 111122223333", zh["current"])
        self.assertIn("version-current", zh["current"])
        self.assertNotIn("需要升级", zh["current"])
        self.assertNotIn("--warn", zh["current"])

        self.assertIn("需要升级", zh["outdated"])
        self.assertIn("version-outdated", zh["outdated"])
        self.assertIn("var(--warn-bg)", zh["outdated"])
        self.assertIn("0.4.0", zh["outdatedInfo"]["title"])
        self.assertIn("111122223333", zh["outdatedInfo"]["title"])

        self.assertIn("版本未知", zh["legacy"])
        self.assertIn("version-unknown", zh["legacy"])
        self.assertIn("版本未知", zh["missing"])

        self.assertIn("Version 0.4.0 · build 111122223333", en["current"])
        self.assertIn("Needs upgrade", en["outdated"])
        self.assertIn("Version unknown", en["legacy"])
        for html in en.values():
            if isinstance(html, str):
                self.assertIsNone(re.search(r"[一-鿿]", html), html)
