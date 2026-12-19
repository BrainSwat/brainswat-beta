"""F60: the new-project dialog's import from a directory on a node — what the preview and a refusal say."""

from __future__ import annotations

import json
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ma_studio

from tests.studio.test_theme_tokens import NODE_BIN

JS = Path(ma_studio.__file__).resolve().parent / "static" / "js"


def run_dialog(expr: str, lang: str = "zh-CN", **data: object) -> object:
    script = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{
  document: {{ getElementById: () => null, addEventListener: () => {{}}, querySelectorAll: () => [] }},
  window: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  navigator: {{ language: {json.dumps(lang)} }}, Date, Map, Set, URLSearchParams,
  setTimeout: () => 0, clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}},
  __data: {json.dumps(data, ensure_ascii=False)},
}};
vm.createContext(ctx);
for (const name of ["i18n.js", "core.js", "project-dialog.js"]) {{
  vm.runInContext(fs.readFileSync({json.dumps(str(JS))} + "/" + name, "utf8"), ctx, {{ filename: name }});
}}
process.stdout.write(JSON.stringify(vm.runInContext({json.dumps(expr)}, ctx)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", timeout=20, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"node failed:\n{proc.stderr}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class NodeImportDialogTests(unittest.TestCase):
    def test_a_preview_says_what_will_be_imported_and_what_is_left_out(self) -> None:
        repo = {"source": "git", "commit": "ab" * 20, "head_branch": "main", "uncommitted": 3, "nested_repos": ["engine/"], "nested_repo_count": 1,
                "file_count": 120, "total_bytes": 5 * 1024 * 1024, "largest": [{"path": "<img src=x>.bin", "bytes": 2048}],
                "limits": {"max_files": 20000, "max_bytes": 268435456}}
        folder = {"source": "directory", "commit": "cd" * 20, "inside_repo": "C:\\Users\\me\\dotfiles",
                  "file_count": 7, "total_bytes": 900, "gitignore": False, "nested_repos": ["vendor/lib/"],
                  "nested_repo_count": 1, "outside_links": ["certs"], "outside_link_count": 1, "largest": []}
        repo_html, folder_html, repo_hint, folder_hint, none = run_dialog(
            "[pdPreviewHtml(__data.repo), pdPreviewHtml(__data.folder),"
            " pdNestedHint({ path: 'C:\\\\src\\\\game\\\\', preview: __data.repo }),"
            " pdNestedHint({ path: '/home/me/dotfiles', preview: __data.folder }),"
            " pdNestedHint({ path: '/p', preview: { source: 'git', nested_repos: [] } })]",
            repo=repo, folder=folder)
        self.assertIn("abababab（分支 main）：120 个文件，共 5.0 MB", repo_html)
        self.assertIn("另有 3 处未提交的改动，不会导入", repo_html)
        # B129: independent repositories inside are said beside the confirm button, each with an import of its own.
        self.assertNotIn("engine/", repo_html)
        self.assertIn("1 个子目录本身是独立的 git 仓库，这个提交里只有指向它们的链接，它们的文件不会导入：engine/", repo_hint["text"])
        self.assertEqual(repo_hint["dirs"], [{"rel": "engine", "path": "C:\\src\\game\\engine"}])
        self.assertEqual(folder_hint["dirs"], [{"rel": "vendor/lib", "path": "/home/me/dotfiles/vendor/lib"}])
        self.assertIsNone(none)
        self.assertIn("&lt;img src=x&gt;.bin（2.0 KB）", repo_html)
        self.assertNotIn("<img", repo_html)
        self.assertIn("256.0 MB", repo_html)
        self.assertIn("不是 git 仓库：将把 7 个文件（共 900 B）做成一次提交导入，目录本身不会被改动", folder_html)
        self.assertIn("C:\\Users\\me\\dotfiles 里面：只导入这个目录的文件", folder_html)
        self.assertIn("没有 .gitignore，所有文件都会导入", folder_html)
        self.assertIn("跳过 1 个嵌套的 git 仓库：vendor/lib/", folder_hint["text"])
        self.assertNotIn("vendor/lib", folder_html)
        self.assertIn("跳过 1 个指向目录外的链接：certs", folder_html)

    def test_a_project_without_code_says_whether_its_node_import_is_running_or_why_it_failed(self) -> None:
        started = (datetime.now(timezone.utc) - timedelta(minutes=7, seconds=5)).isoformat()
        op = {"node_id": "laptop", "path": "C:\\app", "commit": "ab" * 20, "branch": "main", "started_at": started}
        projects = [
            {"project_id": "going", "integration_commit": None, "node_import": {**op, "status": "RUNNING"}},
            {"project_id": "queued", "integration_commit": None, "node_import": {**op, "status": "PENDING"}},
            {"project_id": "broken", "integration_commit": None, "node_import": {
                **op, "status": "FAILED", "result": {"refusal": {"code": "changed", "reason": "x"}}}},
            {"project_id": "silent", "integration_commit": None, "node_import": {
                **op, "status": "FAILED", "result": {"refusal": {"code": "no_answer", "reason": "x"}}}},
            {"project_id": "empty", "integration_commit": None, "node_import": None},
            {"project_id": "done", "integration_commit": "cd" * 20, "node_import": None},
        ]
        states, broken_html, silent_html, branches = run_dialog(
            "appState.live.projects = __data.projects;"
            "[['going', 'queued', 'broken', 'empty', 'done', 'unknown'].map((id) => projectCodeState(id)),"
            " projectCodeStateHtml('broken'), projectCodeStateHtml('silent'),"
            " ['feature/x', 'HEAD', 'bad..name', '', null].map((b) => pdImportBranchName(b))]",
            projects=projects)
        going, queued, broken, empty, done, unknown = states
        self.assertEqual((going["tone"], going["text"]), ("importing", "正在从节点 laptop 导入，已 7 分钟"))
        self.assertEqual(queued["text"], "等节点 laptop 开始导入，已 7 分钟")
        self.assertEqual((broken["tone"], broken["text"]), ("fault", "从节点 laptop 导入失败"))
        # The directory changed since the preview: pushing that commit again cannot work, so the next step is a new
        # preview; a node that went silent gets the same push again.
        self.assertIn('data-code-state-action="repreview"', broken_html)
        self.assertNotIn('data-code-state-action="retry"', broken_html)
        self.assertIn('data-code-state-action="retry"', silent_html)
        self.assertIn(run_dialog("pdRefusalText(__data.r)", r={"refusal": {"code": "changed", "reason": "x"}}), broken_html)
        self.assertEqual(empty["text"], "等待导入代码")
        self.assertIsNone(done)
        self.assertIsNone(unknown)
        # The import branch is not asked in node mode: it is the directory's own branch, or main when that is no name.
        self.assertEqual(branches, ["feature/x", "HEAD", "main", "main", "main"])

    def test_a_refusal_reads_in_plain_words_and_says_how_to_allow_it(self) -> None:
        refusals = [
            {"refusal": {"code": "outside_roots", "reason": "x", "path": "D:\\work\\app",
                         "roots": ["C:\\Users\\me", "E:\\src"], "settings_file": "C:\\ma\\import.json"}},
            {"refusal": {"code": "over_limit", "reason": "x", "file_count": 30000, "total_bytes": 1073741824,
                         "max_files": 20000, "max_bytes": 268435456, "git": False, "settings_file": "C:\\ma\\import.json"}},
            {"refusal": {"code": "over_limit", "reason": "x", "file_count": 30000, "total_bytes": 1073741824,
                         "max_files": 20000, "max_bytes": 268435456, "git": True, "settings_file": "C:\\ma\\import.json"}},
            {"refusal": {"code": "something_new", "reason": "Raw reason from the node"}},
            {"summary": "Diagnostic import_push on laptop: no result after 3 dispatches"},
            {"summary": "import_preview FAILED (0/1 checks, 3ms)",
             "checks": [{"name": "kind", "passed": False, "detail": "Unknown diagnostic kind: import_preview"}]},
        ]
        roots, folder, repo, unknown, lost, old = run_dialog("__data.r.map((r) => pdRefusalText(r))", r=refusals)
        self.assertIn("Worker 版本太旧", old)
        self.assertIn("D:\\work\\app 不在这台节点允许导入的目录里（C:\\Users\\me、E:\\src）", roots)
        self.assertIn("C:\\ma\\import.json 里把它的上级目录加进 \"roots\"", roots)
        self.assertIn("共 30000 个文件、1.0 GB，超过这台节点的上限（20000 个文件、256.0 MB）", folder)
        self.assertIn(".gitignore", folder)
        self.assertNotIn(".gitignore", repo)
        self.assertEqual(unknown, "Raw reason from the node")
        self.assertIn("no result after 3 dispatches", lost)
        english = run_dialog("pdRefusalText(__data.r)", lang="en-US", r=refusals[0])
        self.assertIn("add a parent directory to \"roots\" in C:\\ma\\import.json", english)
