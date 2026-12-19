"""Tests for U27 (Brain chat bubble whitespace) and U28 (Claude empty quota copy)."""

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
STYLES_CSS = STUDIO_STATIC / "styles.css"
I18N_JS = STUDIO_STATIC / "js" / "i18n.js"
CORE_JS = STUDIO_STATIC / "js" / "core.js"
BRAIN_CHAT_JS = STUDIO_STATIC / "js" / "brain-chat.js"
CARDS_JS = STUDIO_STATIC / "js" / "cards.js"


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

CLAUDE_EMPTY_LABEL = "Claude 跑过任务后显示额度"
CLAUDE_EMPTY_HINT = "Claude 的额度只能从它执行任务时的官方输出读到，交互会话里用掉的额度这里看不到"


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


class BrainChatBubbleCssTests(unittest.TestCase):
    def test_bubble_uses_normal_whitespace_and_body_uses_pre_wrap(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")

        msg_match = re.search(r"\.brain-chat-msg\s*\{([^}]*)\}", css)
        self.assertIsNotNone(msg_match, ".brain-chat-msg rule not found")
        msg_block = msg_match.group(1)
        self.assertRegex(msg_block, r"white-space\s*:\s*normal\s*;")
        self.assertNotIn("pre-wrap", msg_block)

        body_match = re.search(r"\.brain-chat-msg-body\s*\{([^}]*)\}", css)
        self.assertIsNotNone(body_match, ".brain-chat-msg-body rule not found")
        body_block = body_match.group(1)
        self.assertRegex(body_block, r"white-space\s*:\s*pre-wrap\s*;")


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class BrainChatBubbleRenderTests(unittest.TestCase):
    def test_renders_compact_body_with_preserved_newlines_and_html_escaping(self) -> None:
        messages = [
            {
                "message_id": "m1",
                "direction": "to_brain",
                "text": "你好",
                "created_at": "2026-04-01T10:00:00Z",
            },
            {
                "message_id": "m2",
                "direction": "from_brain",
                "brain_id": "brain-1",
                "text": "第一行\n第二行 <img src=x onerror=alert(1)>",
                "created_at": "2026-04-01T10:01:00Z",
            },
        ]
        script = f"""
const fs = require("fs");
const vm = require("vm");

const listEl = {{ innerHTML: "", scrollHeight: 100, scrollTop: 0, clientHeight: 100 }};
const ctx = {{
  document: {{
    getElementById: (id) => (id === "brain-chat-messages" ? listEl : null),
    addEventListener: () => {{}},
  }},
  __messages: {json.dumps(messages)},
  Date,
  Set,
  URLSearchParams,
  clearInterval: () => {{}},
  setInterval: () => 0,
  setTimeout: () => 0,
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(BRAIN_CHAT_JS))}, "utf8"), ctx);
vm.runInContext(`
  brainChatState.brainId = "brain-1";
  brainChatState.loading = false;
  brainChatState.messages = __messages;
  renderBrainChatMessages({{ forceScroll: true }});
`, ctx);
process.stdout.write(JSON.stringify({{ html: listEl.innerHTML }}));
"""
        result = _run_node_script(script)
        html = result["html"]

        bodies = re.findall(r'<div class="brain-chat-msg-body">(.*?)</div>', html, flags=re.DOTALL)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0], "你好")
        self.assertEqual(bodies[1], "第一行\n第二行 &lt;img src=x onerror=alert(1)&gt;")
        self.assertNotIn("<img", html)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class ClaudeEmptyQuotaUiTests(unittest.TestCase):
    def _eval_cards(self, state_payload: dict, agent_ids: list[str]) -> dict:
        script = f"""
const fs = require("fs");
const vm = require("vm");

const statePayload = {json.dumps(state_payload)};
const agentIds = {json.dumps(agent_ids)};

const ctx = {{
  document: {{
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  window: {{ innerWidth: 1280, innerHeight: 800 }},
  CSS: {{ escape: (s) => String(s) }},
  Date,
  Math,
  Map,
  Set,
  Number,
  Array,
  clearTimeout: () => {{}},
  setTimeout: () => 0,
}};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(I18N_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CORE_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CARDS_JS))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(CARDS_JS.with_name("inspector-agent.js")))}, "utf8"), ctx);
vm.runInContext("appState.live.connected = true", ctx);
ctx.__statePayload = statePayload;
ctx.__agentIds = agentIds;
const out = vm.runInContext(`
  appState.nodeHub.nodes = __statePayload.nodes || [];
  appState.live.workers = __statePayload.workers || [];
  const res = {{}};
  for (const id of __agentIds) {{
    res[id] = {{
      badge: _renderAgentQuotaBarHtml(id),
      ring: renderAgentQuotaRingHtml(id),
      popover: renderAccountPopoverContent(id),
    }};
  }}
  res;
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        return _run_node_script(script)

    def test_claude_code_empty_quota_shows_reason_and_hint(self) -> None:
        now_iso = "2026-12-06T12:00:00Z"
        state = {
            "nodes": [
                {
                    "node_id": "n1",
                    "executors": [
                        {
                            "agent_id": "claude-native",
                            "executor_type": "claude_code",
                            "account": {
                                "auth_mode": "subscription",
                                "windows": [],
                                "checked_at": now_iso,
                            },
                        },
                    ],
                }
            ],
            "workers": [],
        }
        rendered = self._eval_cards(state, ["claude-native"])["claude-native"]
        self.assertIn(CLAUDE_EMPTY_LABEL, rendered["badge"])
        self.assertNotIn("剩余额度未知", rendered["badge"])
        self.assertIn(CLAUDE_EMPTY_HINT, rendered["popover"])
        self.assertNotIn("暂无配额窗口数据", rendered["popover"])

    def test_claude_code_with_quota_data_keeps_percent_and_observed_time(self) -> None:
        state = {
            "nodes": [],
            "workers": [
                {
                    "agent_id": "claude-with-data",
                    "executor_type": "claude_code",
                    "account": {
                        "auth_mode": "subscription",
                        "source": "claude task",
                        "checked_at": "2026-12-06T12:10:00Z",
                        "observed_at": "2026-12-06T12:00:00Z",
                        "windows": [
                            {
                                "name": "5h",
                                "remaining_percent": 65,
                                "resets_at": "2099-01-01T00:00:00Z",
                            }
                        ],
                    },
                }
            ],
        }
        rendered = self._eval_cards(state, ["claude-with-data"])["claude-with-data"]
        self.assertIn("剩余 65%", rendered["badge"])
        self.assertNotIn(CLAUDE_EMPTY_LABEL, rendered["badge"])
        self.assertNotIn(CLAUDE_EMPTY_HINT, rendered["badge"])
        self.assertIn("剩余 65%", rendered["popover"])
        self.assertIn("数据来自 ", rendered["popover"])
        self.assertIn(" 的会话", rendered["popover"])

    def test_custom_and_other_executors_keep_original_copy(self) -> None:
        now_iso = "2026-12-06T12:00:00Z"
        state = {
            "nodes": [
                {
                    "node_id": "n1",
                    "executors": [
                        {
                            "agent_id": "custom-claude",
                            "executor_type": "custom",
                            "binary": "claude",
                            "account": {
                                "auth_mode": "subscription",
                                "windows": [],
                                "checked_at": now_iso,
                            },
                        },
                        {
                            "agent_id": "codex-agent",
                            "executor_type": "codex",
                            "account": {
                                "auth_mode": "subscription",
                                "windows": [],
                                "checked_at": now_iso,
                            },
                        },
                        {
                            "agent_id": "agy-agent",
                            "executor_type": "agy",
                            "account": {
                                "auth_mode": "subscription",
                                "windows": [],
                                "checked_at": now_iso,
                            },
                        },
                        {
                            "agent_id": "claude-api",
                            "executor_type": "claude_code",
                            "account": {
                                "auth_mode": "api",
                                "windows": [],
                                "checked_at": now_iso,
                            },
                        },
                    ],
                }
            ],
            "workers": [],
        }
        out = self._eval_cards(state, ["custom-claude", "codex-agent", "agy-agent", "claude-api"])
        for agent_id in ("custom-claude", "codex-agent", "agy-agent"):
            self.assertIn("剩余额度未知", out[agent_id]["badge"], agent_id)
            self.assertNotIn(CLAUDE_EMPTY_LABEL, out[agent_id]["badge"], agent_id)
            self.assertNotIn(CLAUDE_EMPTY_HINT, out[agent_id]["badge"], agent_id)
            self.assertIn("暂无配额窗口数据", out[agent_id]["popover"], agent_id)

        self.assertIn("API", out["claude-api"]["badge"])
        self.assertEqual(out["claude-api"]["ring"], "")
        self.assertIn("暂无配额窗口数据", out["claude-api"]["popover"])


@unittest.skipIf(NODE_BIN is None, "Node.js 16+ is required")
class AgyQuotaWithoutModelTests(unittest.TestCase):
    def test_quota_is_shown_before_a_model_is_chosen(self) -> None:
        """B148: a new AGY Agent has no model; its quota was read but never shown."""
        files = json.dumps([str(path) for path in (I18N_JS, CORE_JS, CARDS_JS)])
        result = _run_node_script(f"""
const fs = require("fs"), vm = require("vm");
for (const file of {files}) vm.runInThisContext(fs.readFileSync(file, "utf8"));
""" + """
const soon = new Date(Date.now() + 3600e3).toISOString();
const win = (group, period, remaining_percent) => ({ name: `${group} ${period}`, group, remaining_percent, resets_at: soon });
const read = (model_hint, weekly = 10) => accountForExecutor({ model_hint, account: {
  source: "agy usage", auth_mode: "subscription", checked_at: new Date().toISOString(),
  windows: [win("Claude/GPT", "weekly", 0), win("Claude/GPT", "5h", null), win("Gemini", "weekly", weekly), win("Gemini", "5h", 92)],
} });
const left = (account) => computeAccountQuotaSummary(account).minPercent;
process.stdout.write(JSON.stringify({
  none: left(read("")), all: read("").all_windows.length, out: left(read("", 0)),
  gemini: left(read("gemini-3-pro")), claude: left(read("claude-opus")), named: read("gemini-3-pro").windows.map((w) => w.name),
}));
""")
        self.assertEqual(result, {"none": 10, "all": 4, "out": 0, "gemini": 10, "claude": 0, "named": ["weekly", "5h"]})


if __name__ == "__main__":
    unittest.main()
