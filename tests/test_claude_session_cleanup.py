from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from ma_core.config import WorkerConfig
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.mock_adapter import MockAdapter
from ma_worker.daemon import WorkerDaemon


def _worktree_prefix(path: Path) -> str:
    return "".join(char if char.isascii() and char.isalnum() else "-" for char in str(path.resolve())) + "-"


def _session_record(projects: Path, name: str, timestamp: float) -> Path:
    project = projects / name
    files = project / "session" / "subagents"
    files.mkdir(parents=True)
    record = files / "transcript.jsonl"
    record.touch()
    for path in (record, files, files.parent, project):
        os.utime(path, (timestamp, timestamp))
    return project


@pytest.fixture
def session_root(tmp_path):
    # The project directory name embeds the absolute worktree path, which can push
    # the transcript past MAX_PATH. Use the same spelling for setup, pruning, and teardown.
    root = str(tmp_path)
    if os.name == "nt" and not root.startswith("\\\\?\\"):
        root = "\\\\?\\UNC\\" + root[2:] if root.startswith("\\\\") else "\\\\?\\" + root
    with tempfile.TemporaryDirectory(dir=root) as directory:
        yield Path(directory)


@pytest.fixture
def projects(session_root, monkeypatch):
    config = session_root / "claude-config"
    projects = config / "projects"
    projects.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("HOME", str(session_root / "home"))
    monkeypatch.setenv("USERPROFILE", str(session_root / "home"))
    return projects


def test_prune_only_stale_orphaned_worker_records(projects, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worktrees = Path("work trees.v1") / "worker_wt"
    (worktrees / "live.attempt_1").mkdir(parents=True)
    prefix = _worktree_prefix(worktrees)
    old = time.time() - 7200

    orphan = _session_record(projects, prefix + "old-attempt-1", old)
    live = _session_record(projects, prefix + "live-attempt-1", old)
    recent = _session_record(projects, prefix + "recent-attempt-1", old)
    (recent / "session" / "subagents" / "transcript.jsonl").touch()
    other = _session_record(projects, prefix.removesuffix("-") + "2-other-project", old)
    root_record = _session_record(projects, prefix.removesuffix("-"), old)
    nested = _session_record(other, prefix + "nested-attempt", old)
    os.utime(other, (old, old))
    matching_file = projects / (prefix + "plain-file")
    matching_file.touch()
    os.utime(matching_file, (old, old))

    assert ClaudeCodeCliAdapter().prune_session_records(worktrees, 3600) == [orphan.name]
    assert not orphan.exists()
    for path in (live, recent, other, root_record, nested, matching_file):
        assert path.exists()


def test_claude_config_dir_overrides_home(projects, session_root, tmp_path, monkeypatch):
    home = session_root / "home"
    worktrees = tmp_path / "wt"
    old = time.time() - 7200
    name = _worktree_prefix(worktrees) + "old-attempt"
    configured = _session_record(projects, name, old)
    default = _session_record(home / ".claude" / "projects", name, old)
    adapter = ClaudeCodeCliAdapter()

    assert adapter.prune_session_records(worktrees, 3600) == [name]
    assert not configured.exists()
    assert default.exists()

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert adapter.prune_session_records(worktrees, 3600) == [name]
    assert not default.exists()


def test_prune_logs_deletion_failure_and_continues(projects, tmp_path, monkeypatch, caplog):
    worktrees = tmp_path / "wt"
    prefix = _worktree_prefix(worktrees)
    old = time.time() - 7200
    failed = _session_record(projects, prefix + "failed-delete", old)
    orphan = _session_record(projects, prefix + "old-attempt", old)
    rmtree = shutil.rmtree

    def fail_one(path, *args, **kwargs):  # it stays in place while the fixtures clean up
        if path == failed:
            raise PermissionError("test deletion denied")
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_one)
    assert ClaudeCodeCliAdapter().prune_session_records(worktrees, 3600) == [orphan.name]
    assert failed.exists()
    assert not orphan.exists()
    assert "test deletion denied" in caplog.text


def test_worker_sweeps_each_adapter_with_worktree_retention(projects, tmp_path, monkeypatch):
    monkeypatch.setenv("MA_WORKTREE_RETENTION_HOURS", "2")
    config = WorkerConfig(node_id="n1", local_root=tmp_path / "worker", allow_loopback_dev=True)
    claude = ClaudeCodeCliAdapter()
    other = MockAdapter("mock-worker")
    worker = WorkerDaemon(config, adapters={adapter.agent_id: adapter for adapter in (claude, other)})
    for adapter in (claude, other):
        monkeypatch.setattr(adapter, "prune_session_records", Mock(wraps=adapter.prune_session_records))

    now = time.time()
    stale = config.worktrees_dir / "stale"
    stale.mkdir()
    os.utime(stale, (now - 10800, now - 10800))
    prefix = _worktree_prefix(config.worktrees_dir)
    expired = _session_record(projects, prefix + "stale", now - 10800)
    resumable = _session_record(projects, prefix + "resumable", now - 5400)

    assert worker._sweep_stale_worktrees(now=now) == [str(stale)]
    assert worker._sweep_stale_worktrees(now=now + 1) == []
    for adapter in (claude, other):
        adapter.prune_session_records.assert_called_once_with(config.worktrees_dir, 7200)
    assert not expired.exists()
    assert resumable.exists()
