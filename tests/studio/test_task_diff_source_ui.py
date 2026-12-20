"""B107 ③: the task diff says when it was read from the report's commit or the merge commit, not the task branch."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "file-viewer.js", "inspector-diff.js")]
CJK = re.compile(r"[一-鿿]")
FILE = {"path": "a.txt", "status": "M", "additions": 1, "deletions": 0, "patch": "+x\n", "truncated": False}


def _render(sources: list[str | None]) -> list[str]:
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null }},
  localStorage: {{ getItem: () => "zh", setItem: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, String, Promise, Error, Object,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.sources = {json.dumps(sources)};
ctx.file = {json.dumps(FILE)};
process.stdout.write(JSON.stringify(vm.runInContext(`sources.map((source) => {{
  taskDiffState.key = "k"; taskDiffState.open = true; taskDiffState.loading = false; taskDiffState.error = null;
  taskDiffState.data = {{ files: [file], total_files: 1, truncated: false, ...(source ? {{ source }} : {{}}) }};
  return renderTaskDiffBodyHtml("k");
}})`, ctx)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


def _fetch_error(body: dict) -> str:
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null }},
  localStorage: {{ getItem: () => "zh", setItem: () => {{}} }},
  Date, Math, Map, Set, Number, Array, JSON, String, Promise, Error, Object, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
  fetch: async () => ({{ ok: false, status: 409, text: async () => {json.dumps(json.dumps(body))} }}),
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext('fetchTaskDiff("task-1", "demo", 1)', ctx).then(
  () => process.stdout.write(JSON.stringify("no error")),
  (err) => process.stdout.write(JSON.stringify(err.message)),
);
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


class TaskDiffSourceUiTests(unittest.TestCase):
    def test_a_cleaned_up_attempt_gets_a_plain_message(self) -> None:
        cleaned = _fetch_error({"detail": {"code": "branch_cleaned", "message": "The task branch was cleaned up"}})
        self.assertIn("分支已清理", cleaned)
        self.assertEqual(_fetch_error({"detail": "Some other reason"}), "Some other reason")

    def test_keys_have_zh_and_en_entries(self) -> None:
        source = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        for key in ("diff.sourceHead", "diff.sourceMerge", "diff.branchCleaned"):
            match = re.search(r'"' + re.escape(key) + r'":\s*\["([^"]+)",\s*"([^"]+)"\]', source)
            self.assertIsNotNone(match, f"missing zh/en pair for {key}")
            self.assertTrue(CJK.search(match.group(1)), key)

    def test_only_a_cleaned_up_branch_gets_a_source_note(self) -> None:
        branch, missing, head, merge = _render(["branch", None, "head_commit", "merge_commit"])
        for html in (branch, missing):
            self.assertNotIn("tdiff-source", html)
            self.assertIn("a.txt", html)
        self.assertIn("任务分支已清理，按报告记录的提交显示", head)
        self.assertIn("合入集成分支的整体改动", merge)
        self.assertIn("a.txt", merge)
