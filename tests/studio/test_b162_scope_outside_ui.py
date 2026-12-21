"""B162: files a task changed outside its scope are shown before the operator accepts.

Four places: the task timeline, the chat card, the inbox item and the task drawer.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio import test_b87f_drawer_warning as drawer
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "task-status.js", "inbox.js", "chat.js")]
SEVEN = [f"tools/extra_{n}.py" for n in range(5)]  # the Broker sends five names with the full count


def _texts(lang: str) -> dict:
    script = f"""
const fs = require("fs"), vm = require("vm");
const el = () => ({{ addEventListener() {{}}, classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }}, dataset: {{}}, style: {{}} }});
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null, querySelectorAll: () => [],
              createElement: el, documentElement: el() }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams, Promise, Error, Object, String,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const out = vm.runInContext(`
  setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});
  const digest = {{ checks: [{{ name: "unit", passed: true }}], diff_stats: {{ files_changed: 9 }},
                   scope_outside_count: 7, scope_outside_files: {json.dumps(SEVEN)} }};
  const timeline = (d) => translateTaskEventsToTimeline([{{ event_type: "task.submitted", occurred_at: "2026-12-21T10:00:00Z",
    payload: {{ digest: d }} }}]).map((row) => row.text);
  ({{
    few: scopeOutsideText(2, ["a.py", "b.py"]),
    none: scopeOutsideText(0, []),
    countOnly: scopeOutsideText(3, []),
    timeline: timeline(digest),
    timelineClean: timeline({{ checks: [], scope_outside_count: 0 }}),
    chat: chatDigestText(digest),
    chatClean: chatDigestText({{ checks: [{{ name: "unit", passed: true }}] }}),
    inbox: formatInboxItem({{ kind: "review", task_title: "Fix login", agent_id: "desk",
                             scope_outside: {{ count: 7, files: {json.dumps(SEVEN)} }} }}).desc,
    inboxClean: formatInboxItem({{ kind: "review", task_title: "Fix login", agent_id: "desk" }}).desc,
  }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class ScopeOutsideTextTests(unittest.TestCase):
    def test_timeline_chat_and_inbox_name_the_files_and_the_full_count(self) -> None:
        for lang, phrase, more in (("zh", "7 个文件超出改动范围", "另有 2 个"), ("en", "7 files outside the change scope", "and 2 more")):
            out = _texts(lang)
            for where in ("chat", "inbox"):
                self.assertIn(phrase, out[where], (lang, where))
                self.assertIn("tools/extra_0.py", out[where])
                self.assertIn("tools/extra_4.py", out[where])
                self.assertIn(more, out[where])
            (line,) = out["timeline"]
            self.assertIn(phrase, line)
            self.assertIn(more, line)
            self.assertIn("a.py", out["few"])
            self.assertNotIn(more.split()[0], out["few"])  # two of two shown: nothing more to count
            self.assertEqual(out["none"], "")
            self.assertTrue(out["countOnly"])

    def test_nothing_is_said_when_no_file_is_outside(self) -> None:
        for lang, word in (("zh", "超出"), ("en", "outside")):
            out = _texts(lang)
            for where in ("chatClean", "inboxClean"):
                self.assertNotIn(word, out[where], (lang, where))
            self.assertNotIn(word, out["timelineClean"][0])

    def test_drawer_lists_every_file_before_the_accept_button(self) -> None:
        for lang, title, hint in (
            ("zh", "超出改动范围的文件（2 个）", "不想要就打回"),
            ("en", "Files outside the change scope (2)", "send it back"),
        ):
            html = drawer._render(lang)
            block = html["outside"].split("data-scope-outside", 1)[1].split("</ul>", 1)[0]
            self.assertIn(title, block, lang)
            self.assertIn(hint, block)
            self.assertIn("tools/debug_&lt;1&gt;.py", block)  # agent-written names are escaped
            self.assertIn("notes/scratch.md", block)
            self.assertLess(html["outside"].index("data-scope-outside"), html["outside"].index("btn-drawer-accept"))
            self.assertNotIn("data-scope-outside", html["calm"])


if __name__ == "__main__":
    unittest.main()
