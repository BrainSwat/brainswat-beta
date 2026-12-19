"""B46: the node hub flags an Agent ID that another node also uses."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio

from test_chat_quota_ui import NODE_BIN

NODE_HUB_JS = Path(ma_studio.__file__).resolve().parent / "static" / "js" / "node-hub.js"


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    body_start = source.index("{", source.index(")", start))
    depth = 0
    for pos in range(body_start, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[start : pos + 1]
    raise AssertionError(f"unterminated function {name}")


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class DuplicateAgentNameTests(unittest.TestCase):
    def test_lists_other_nodes_that_use_the_same_agent_id(self) -> None:
        fn = _extract_function(NODE_HUB_JS.read_text(encoding="utf-8"), "nodesSharingAgentId")
        nodes = [
            {"node_id": "desk", "configured_executors": [{"agent_id": "local-mock-1"}], "executors": []},
            {"node_id": "laptop", "configured_executors": [], "executors": [{"agent_id": "local-mock-1"}]},
            {"node_id": "gpu", "configured_executors": [{"agent_id": "my-codex"}]},
        ]
        script = (
            f"const appState = {{ nodeHub: {{ nodes: {json.dumps(nodes)} }} }};\n{fn}\n"
            "console.log(JSON.stringify([nodesSharingAgentId('desk', 'local-mock-1'),"
            " nodesSharingAgentId('gpu', 'my-codex')]));"
        )
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [["laptop"], []])

    def test_executor_row_renders_the_warning(self) -> None:
        source = NODE_HUB_JS.read_text(encoding="utf-8")
        self.assertRegex(source, re.escape("nodesSharingAgentId(selectedNode.node_id, ex.agent_id)"))
        self.assertIn('t("nh.dupNamePill"', source)
        i18n_js = (NODE_HUB_JS.parent / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("重名", i18n_js)


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class TypedAgentIdSurvivesRedrawTests(unittest.TestCase):
    def test_redraw_reapplies_the_typed_id_to_its_row(self) -> None:
        """B122: after a data refresh the row offered "Enabled" for the recommended ID, not "+ Enable" for the typed one."""
        fn = _extract_function(NODE_HUB_JS.read_text(encoding="utf-8"), "renderNodeHubModal")
        script = (
            "const calls = [];\n"
            "class Event { constructor(type) { this.type = type; } }\n"
            "const typed = { dispatchEvent: (event) => calls.push(`row handler: ${event.type}`) };\n"
            "const bodyEl = { querySelectorAll: (sel) => (sel.includes('data-tool-wid') && sel.includes('data-user-edited') ? [typed] : []) };\n"
            "const document = { getElementById: () => bodyEl };\n"
            "const trackUserEdits = () => {}, captureEditedFields = () => ({});\n"
            "const renderNodeHubBody = () => calls.push('redraw'), restoreEditedFields = () => calls.push('restore');\n"
            f"{fn}\nrenderNodeHubModal();\nconsole.log(JSON.stringify(calls));"
        )
        proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), ["redraw", "restore", "row handler: input"])


if __name__ == "__main__":
    unittest.main()
