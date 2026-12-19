"""Merge continuations can be resolved without writing the linked worktree index."""

import subprocess

import pytest

from ma_worker.workspace_git import GitWorkspace, PreparedWorktree


CONFLICT_PATH = "draft[1].md"


def git(path, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=check,
    )


@pytest.fixture
def merge_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / CONFLICT_PATH).write_text("original\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Original")

    path = tmp_path / "linked"
    git(repo, "worktree", "add", "-qb", "resolution", str(path))
    (repo / CONFLICT_PATH).write_text("previous attempt\n", encoding="utf-8")
    git(repo, "commit", "-qam", "Previous attempt")
    previous = git(repo, "rev-parse", "HEAD").stdout.strip()
    (path / CONFLICT_PATH).write_text("integration\n", encoding="utf-8")
    git(path, "commit", "-qam", "Integration")
    base = git(path, "rev-parse", "HEAD").stdout.strip()

    assert git(path, "-c", "rerere.enabled=false", "merge", "--no-commit", previous, check=False).returncode == 1
    assert (path / ".git").is_file()
    assert git(path, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() == [CONFLICT_PATH]
    return {"base_commit": base}, PreparedWorktree(path, "resolution", {}, previous, (CONFLICT_PATH,))


def test_worker_stages_only_resolved_conflict_and_merge_commit_keeps_resolution(merge_worktree, capsys):
    spec, worktree = merge_worktree
    resolution = "Integration and previous attempt\n================================\n"
    (worktree.path / CONFLICT_PATH).write_text(resolution, encoding="utf-8")
    (worktree.path / "draft1.md").write_text("untracked\n", encoding="utf-8")
    (worktree.path / "tracked.txt").write_text("unstaged change\n", encoding="utf-8")

    assert GitWorkspace.merge_failure(spec, worktree) is None
    assert git(worktree.path, "ls-files", "--unmerged").stdout == ""
    assert git(worktree.path, "diff", "--cached", "--name-only").stdout.splitlines() == [CONFLICT_PATH]
    assert git(worktree.path, "ls-files", "--others", "--exclude-standard").stdout.splitlines() == ["draft1.md"]
    assert git(worktree.path, "rev-parse", "HEAD").stdout.strip() == spec["base_commit"]
    assert GitWorkspace.merge_failure(spec, worktree) is None
    log_lines = capsys.readouterr().out.splitlines()
    assert len(log_lines) == 1
    assert CONFLICT_PATH in log_lines[0]

    git(worktree.path, "commit", "--no-edit")
    assert git(worktree.path, "show", f"HEAD:{CONFLICT_PATH}").stdout == resolution
    assert git(worktree.path, "show", "-s", "--format=%P").stdout.split() == [
        spec["base_commit"], worktree.merge_commit,
    ]


def test_worker_leaves_marked_conflict_unmerged(merge_worktree):
    spec, worktree = merge_worktree

    assert GitWorkspace.merge_failure(spec, worktree) == (
        f"Merge resolution incomplete: unmerged index entries in {CONFLICT_PATH!r}; "
        f"conflict markers in {CONFLICT_PATH!r}"
    )
    assert git(worktree.path, "ls-files", "--unmerged").stdout


def test_worker_stages_deleted_conflict(merge_worktree):
    spec, worktree = merge_worktree
    (worktree.path / CONFLICT_PATH).unlink()

    assert GitWorkspace.merge_failure(spec, worktree) is None
    assert git(worktree.path, "ls-files", "--unmerged").stdout == ""
    assert git(worktree.path, "diff", "--cached", "--name-status").stdout.splitlines() == [f"D\t{CONFLICT_PATH}"]


def test_merge_check_can_leave_the_index_untouched(merge_worktree):
    spec, worktree = merge_worktree
    (worktree.path / CONFLICT_PATH).write_text("resolved\n", encoding="utf-8")

    assert GitWorkspace.merge_failure(spec, worktree, stage_resolved=False) == (
        f"Merge resolution incomplete: unmerged index entries in {CONFLICT_PATH!r}"
    )
    assert git(worktree.path, "ls-files", "--unmerged").stdout
