"""Tests for shared Studio agent product icons (agent-icons.js)."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from test_chat_quota_ui import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
INDEX_HTML = STUDIO_STATIC / "index.html"
JS_DIR = STUDIO_STATIC / "js"
I18N_JS = JS_DIR / "i18n.js"
CORE_JS = JS_DIR / "core.js"
LIVE_JS = JS_DIR / "live.js"
CARDS_JS = JS_DIR / "cards.js"
AGENT_ICONS_JS = JS_DIR / "agent-icons.js"

KNOWN_PROVIDER_TYPES = (
    "claude_code",
    "codex",
    "agy",
    "dsh",
    "opencode",
    "workbuddy",
    "acp",
    "cursor",
    "aider",
    "openhands",
    "openai_api",
    "generic_mcp",
    "mock",
    "custom_cli",
)

CONSUMER_FILES = (
    "node-hub.js",
    "cards.js",
    "inspector-agent.js",
    "brain-chat.js",
    "chat.js",
    "run-mode.js",
    "dag.js",
    "task-drawer.js",
    "inbox.js",
    "dispatch-modal.js",
)


class AgentIconsStaticTests(unittest.TestCase):
    def test_script_registered_before_consumers_and_bootstrap(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        referenced = re.findall(r'<script\s+src="/js/([^"]+)"\s*></script>', html)
        self.assertIn("agent-icons.js", referenced)
        self.assertIn("bootstrap.js", referenced)
        icon_idx = referenced.index("agent-icons.js")
        self.assertLess(icon_idx, referenced.index("bootstrap.js"))
        for consumer in ("node-hub.js", "cards.js", "chat.js", "dispatch-modal.js"):
            self.assertLess(
                icon_idx,
                referenced.index(consumer),
                f"agent-icons.js must load before {consumer} in index.html",
            )

    def test_consumers_call_shared_icon_helper(self) -> None:
        for filename in CONSUMER_FILES:
            source = (JS_DIR / filename).read_text(encoding="utf-8")
            self.assertRegex(
                source,
                r"\bagentIcon(?:ForAgent|Html)\s*\(",
                f"{filename} must call agentIconForAgent or agentIconHtml",
            )


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class AgentIconsRuntimeTests(unittest.TestCase):
    def test_known_types_opencode_detection_and_safe_fallback(self) -> None:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const ctx = {{
  document: {{
    getElementById: () => null,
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
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(LIVE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CARDS_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(AGENT_ICONS_JS))}, "utf8"), ctx);

vm.runInContext(`
  appState.data = {{
    active_canvas_id: "c1",
    inventory: {{
      agents: [
        {{ id: "cc-1", name: "Claude Main", provider: {{ type: "claude_code" }} }},
        {{ id: "oc-1", name: "OpenCode Runner", provider: {{ type: "acp" }} }},
        {{ id: "acp-1", name: "Generic ACP", provider: {{ type: "acp" }} }},
      ],
      projects: [],
      envs: [],
    }},
    canvases: [{{ id: "c1", name: "Main", cards: [], edges: [] }}],
  }};
  appState.live.workers = [
    {{ agent_id: "codex-1", executor_type: "codex", health: "READY" }},
    {{ agent_id: "oc-cmd", executor_type: "acp", command: ["opencode", "acp"], health: "READY" }},
    {{ agent_id: "wb-cmd", executor_type: "acp", command: ["codebuddy", "--acp"], health: "READY" }},
  ];

  const glyphKeys = Object.keys(AGENT_ICON_GLYPHS);
  const renderedByType = {{}};
  for (const k of glyphKeys) {{
    renderedByType[k] = agentIconHtml(k);
  }}
  globalThis.__out = {{
    glyphKeys,
    renderedByType,
    unknownFallback: agentIconHtml("some_unknown_tool"),
    emptyFallback: agentIconHtml(""),
    claudeAgent: agentIconForAgent(appState.data.inventory.agents[0]),
    openCodeByName: agentIconForAgent(appState.data.inventory.agents[1]),
    openCodeByCmd: agentIconForAgent("oc-cmd"),
    workBuddyByCmd: agentIconForAgent("wb-cmd"),
    genericAcp: agentIconForAgent(appState.data.inventory.agents[2]),
    codexById: agentIconForAgent("codex-1"),
    nullSafe: agentIconForAgent(null),
    undefSafe: agentIconForAgent(undefined),
    missingIdSafe: agentIconForAgent("does-not-exist"),
  }};
`, ctx);
process.stdout.write(JSON.stringify(ctx.__out));
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", script],
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)

        for provider_type in KNOWN_PROVIDER_TYPES:
            self.assertIn(provider_type, res["glyphKeys"], f"Missing glyph map entry for {provider_type}")
            html = res["renderedByType"][provider_type]
            self.assertIn('aria-hidden="true"', html)
            self.assertIn("<svg ", html)
            self.assertIn(f'data-agent-icon="{provider_type}"', html)
            self.assertRegex(html, r'title="[^"]+"')

        self.assertIn('data-agent-icon="custom_cli"', res["unknownFallback"])
        self.assertIn('data-agent-icon="custom_cli"', res["emptyFallback"])

        self.assertIn('data-agent-icon="claude_code"', res["claudeAgent"])
        self.assertIn('title="Claude Code"', res["claudeAgent"])

        self.assertIn('data-agent-icon="opencode"', res["openCodeByName"])
        self.assertIn('title="OpenCode"', res["openCodeByName"])
        self.assertIn('data-agent-icon="opencode"', res["openCodeByCmd"])
        self.assertIn('title="OpenCode"', res["openCodeByCmd"])
        self.assertIn('title="WorkBuddy"', res["workBuddyByCmd"])

        self.assertIn('data-agent-icon="acp"', res["genericAcp"])
        self.assertIn('title="ACP"', res["genericAcp"])

        self.assertIn('data-agent-icon="codex"', res["codexById"])
        self.assertIn('title="Codex"', res["codexById"])

        for key in ("nullSafe", "undefSafe", "missingIdSafe"):
            self.assertIn('data-agent-icon="custom_cli"', res[key])
            self.assertIn('aria-hidden="true"', res[key])


if __name__ == "__main__":
    unittest.main()
