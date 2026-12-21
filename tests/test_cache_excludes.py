"""B43: build and tool caches never get committed into a task branch, even without a .gitignore."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from ma_git.git_http_gateway import init_bare_repo
from ma_git.worktree_manager import (
    CACHE_EXCLUDE_PATTERNS,
    MAX_ADDED_OUTSIDE_SCOPE,
    TASK_TMP_DIR,
    WorktreeManager,
    ensure_cache_excludes,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True)


class CacheExcludeTests(unittest.TestCase):
    def _prepare(self, tmp_path: Path) -> tuple[WorktreeManager, Path, str, str]:
        bare_dir = init_bare_repo(tmp_path / "bare", "cachetest")
        base_sha = _git(bare_dir, "rev-parse", "refs/heads/agent/integration").strip()
        mgr = WorktreeManager(tmp_path / "repos", tmp_path / "wt")
        wt, branch = mgr.prepare_worktree(
            project_id="cachetest", remote_url=str(bare_dir), task_id="t-1",
            attempt_no=1, agent_id="mock", base_commit=base_sha,
        )
        return mgr, wt, branch, base_sha

    def test_caches_are_not_committed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, wt, branch, base_sha = self._prepare(Path(tmp))
            (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (wt / "__pycache__").mkdir()
            (wt / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"\x00")
            (wt / ".pytest_cache").mkdir()
            (wt / ".pytest_cache" / "README.md").write_text("cache\n", encoding="utf-8")
            (wt / "node_modules" / "x").mkdir(parents=True)
            (wt / "node_modules" / "x" / "index.js").write_text("1\n", encoding="utf-8")
            (wt / "calc.egg-info").mkdir()
            (wt / "calc.egg-info" / "PKG-INFO").write_text("Name: calc\n", encoding="utf-8")

            mgr.commit_and_push(wt_path=wt, branch=branch, task_id="t-1", agent_id="mock", title="add")

            changed = _git(wt, "diff", "--name-only", base_sha, "HEAD").split()
            self.assertEqual(changed, ["calc.py"])

    def test_leftover_files_block_the_push_unless_they_are_in_the_temporary_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, wt, _branch, base_sha = self._prepare(Path(tmp))
            (wt / TASK_TMP_DIR).mkdir()
            (wt / TASK_TMP_DIR / "src.tar").write_bytes(b"x" * 5000)
            (wt / "src").mkdir()
            for i in range(MAX_ADDED_OUTSIDE_SCOPE + 1):
                (wt / "src" / f"part{i}").write_bytes(b"x\n" * 10)

            def check(**kw):
                return mgr.run_hygiene_checks(wt_path=wt, base_commit=base_sha, **kw)

            # Inside the declared scope, many new files are a normal change; the temporary directory never counts.
            self.assertTrue(check(scope_paths=["src/**"], max_added_bytes=1000).all_passed)
            outside = check(scope_paths=["docs/**"])
            self.assertFalse(outside.path_policy_passed)
            self.assertIn({"path": "src/part0", "reason": "outside_allowed_paths"}, outside.findings)
            too_big = check(scope_paths=["src/**"], max_added_bytes=400)
            self.assertFalse(too_big.path_policy_passed)
            self.assertIn(
                {"path": "(all new files together)", "size_bytes": 420, "limit_bytes": 400}, too_big.findings,
            )

    def test_existing_exclude_entries_are_kept_and_not_duplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr, wt, _branch, _sha = self._prepare(Path(tmp))
            base = mgr.repos_dir / "cachetest"
            exclude = Path(_git(base, "rev-parse", "--git-path", "info/exclude").strip())
            if not exclude.is_absolute():
                exclude = base / exclude
            exclude.write_text(exclude.read_text(encoding="utf-8") + "/AGENTS.md\n", encoding="utf-8")

            self.assertFalse(ensure_cache_excludes(base))
            self.assertFalse(ensure_cache_excludes(wt))
            lines = exclude.read_text(encoding="utf-8").splitlines()
            self.assertIn("/AGENTS.md", lines)
            for pattern in CACHE_EXCLUDE_PATTERNS:
                self.assertEqual(lines.count(pattern), 1, pattern)

    def test_tracked_files_matching_a_pattern_still_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mgr, wt, branch, base_sha = self._prepare(tmp_path)
            vendored = wt / "node_modules" / "keep.js"
            vendored.parent.mkdir()
            vendored.write_text("1\n", encoding="utf-8")
            _git(wt, "add", "-f", "node_modules/keep.js")
            mgr.commit_and_push(wt_path=wt, branch=branch, task_id="t-1", agent_id="mock", title="vendor")
            vendored.write_text("2\n", encoding="utf-8")
            sha = mgr.commit_and_push(wt_path=wt, branch=branch, task_id="t-1", agent_id="mock", title="bump")
            self.assertTrue(sha)
            self.assertEqual(_git(wt, "show", "HEAD:node_modules/keep.js"), "2\n")


if __name__ == "__main__":
    unittest.main()
