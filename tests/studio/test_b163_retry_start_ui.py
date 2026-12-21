"""B163: Studio says where a retried or rejected task starts again, and "redo from scratch" asks for exactly that."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = [str(JS_DIR / n) for n in ("i18n.js", "core.js")]


def _start_texts(lang: str) -> dict:
    script = f"""
const fs = require("fs"), vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelector: () => null, querySelectorAll: () => [],
              documentElement: {{ dataset: {{}}, classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }}, style: {{}} }} }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams, Promise, Error, Object, String,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(FILES)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
const out = vm.runInContext(`
  setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});
  ({{
    base: taskStartText({{ session: "new", code: "base", commit: "abc123" }}),
    branch: taskStartText({{ session: "continue", code: "branch", branch: "agent/p/t/x-a1", files: 3 }}),
    branchNoCount: taskStartText({{ session: "new", code: "branch", branch: "agent/p/t/x-a1" }}),
    worktree: taskStartText({{ session: "continue", code: "worktree" }}),
    merge: taskStartText({{ session: "new", code: "merge" }}),
    integration: taskStartText({{ session: "new", code: "integration" }}),
    none: taskStartText(undefined) + taskStartText({{}}),
  }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class RetryStartTextTests(unittest.TestCase):
    def test_each_start_is_put_in_plain_words_in_both_languages(self) -> None:
        zh, en = _start_texts("zh"), _start_texts("en")
        self.assertEqual(zh["base"], "新会话，从任务的起始提交重新开始")
        self.assertEqual(en["base"], "new session, starting again from the task's starting commit")
        self.assertIn("沿用原会话", zh["branch"])
        self.assertIn("已改 3 个文件", zh["branch"])
        self.assertIn("3 files changed on it", en["branch"])
        self.assertNotIn("{files}", zh["branchNoCount"] + en["branchNoCount"])
        self.assertIn("没推送", zh["worktree"])
        self.assertIn("unpushed", en["worktree"])
        self.assertIn("集成分支", zh["merge"])
        self.assertEqual(zh["integration"], "新会话，从最新的集成分支重新开始")
        self.assertEqual(en["integration"], "new session, starting again from the current integration head")
        self.assertEqual((zh["none"], en["none"]), ("", ""))
        for text in en.values():
            self.assertNotRegex(text, r"[一-鿿]")


class RedoFromScratchWiringTests(unittest.TestCase):
    """The button and the option send what their words say; a plain retry no longer calls itself a redo."""

    def test_the_redo_button_and_the_drawer_option_ask_for_the_base(self) -> None:
        dag = (JS_DIR / "dag.js").read_text(encoding="utf-8")
        handler = dag.split('getElementById("btn-session-retry")', 1)[1].split('getElementById("btn-session-drop")', 1)[0]
        self.assertIn("from_base: true", handler)
        drawer = (JS_DIR / "task-drawer.js").read_text(encoding="utf-8")
        handler = drawer.split('querySelector("#btn-drawer-retry")', 1)[1].split("runLiveTaskAction(", 1)[0]
        self.assertIn('querySelector("#chk-live-retry-from-base")?.checked) extra.from_base = true', handler)
        # The inbox's retry stays a plain retry: it continues the last attempt.
        inbox = (JS_DIR / "inbox.js").read_text(encoding="utf-8")
        self.assertIn('runLiveTaskAction(item.task_id, "retry")', inbox)

    def test_prompt_and_toast_no_longer_call_every_retry_a_redo_from_scratch(self) -> None:
        live = (JS_DIR / "live.js").read_text(encoding="utf-8")
        self.assertIn('t(payload.from_base ? "live.retryBasePrompt" : "live.retryTaskPrompt")', live)
        i18n = (JS_DIR / "i18n.js").read_text(encoding="utf-8")
        for key in ("live.retryTaskPrompt", "live.taskRetriedToast"):
            line = next(ln for ln in i18n.splitlines() if f'"{key}"' in ln)
            self.assertNotIn("从头重做", line)
            self.assertNotIn("from scratch", line)
        # A reject that used the last try queues nothing, and the notice says so.
        self.assertIn('res?.status === "FAILED_EXHAUSTED"\n        ? t("live.taskRejectedExhaustedToast"', live)
        exhausted = next(ln for ln in i18n.splitlines() if '"live.taskRejectedExhaustedToast"' in ln)
        self.assertIn("没有重新排队", exhausted)
        self.assertIn("not queued again", exhausted)
        title = next(ln for ln in i18n.splitlines() if '"dag.btnRetryTitle"' in ln)
        self.assertNotIn("集成分支", title)  # it starts from the task's own base commit, not the integration head
        self.assertIn("上一轮的分支保留", title)


if __name__ == "__main__":
    unittest.main()
