"""Regressions for batch 14b Worker and Broker fixes."""

import subprocess

import pytest
from helpers import sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.security import NAMED_SECRET_PATTERNS, redact_secrets
from ma_worker.workspace_git import GitWorkspace, PreparedWorktree


def test_merge_check_allows_setext_heading_and_still_rejects_staged_markers(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "Base")
    base = git("rev-parse", "HEAD")
    worktree = PreparedWorktree(path=tmp_path, branch="test", git_env={}, merge_commit=base)
    spec = {"base_commit": base}
    readme = tmp_path / "README.md"

    readme.write_text("Heading\n=======\n", encoding="utf-8")
    git("add", "README.md")
    assert GitWorkspace.merge_failure(spec, worktree) is None

    readme.write_text(
        "<" * 7 + " HEAD\nours\n=======\ntheirs\n" + ">" * 7 + " previous\n",
        encoding="utf-8",
    )
    git("add", "README.md")
    assert git("ls-files", "--unmerged") == ""
    assert GitWorkspace.merge_failure(spec, worktree) == "Merge resolution incomplete: conflict markers in 'README.md'"


def test_secret_scan_preserves_task_diff_class_name():
    # Construct the fixture at runtime so the pre-fix scanner can check this diff.
    prefix = "task"
    text = f'class="{prefix}-diff-file-summary"'
    assert not any(pattern.search(text) for _, pattern in NAMED_SECRET_PATTERNS)
    assert redact_secrets(text) == text


@pytest.mark.parametrize(("prefix", "rules"), [
    ("sk-", {"api_key_prefix"}),
    ("sk-ant-", {"api_key_prefix", "anthropic_api_key"}),
    ("ghp_", {"github_token"}),
    ("Bearer ", {"bearer_token"}),
])
def test_secret_prefix_requires_a_boundary(prefix, rules):
    example = prefix + "a1" * 10
    standalone = f"value: {example}"
    embedded = f"word{example}"
    assert {name for name, pattern in NAMED_SECRET_PATTERNS if pattern.search(standalone)} == rules
    assert redact_secrets(standalone) == "value: [REDACTED_SECRET]"
    assert not any(pattern.search(embedded) for _, pattern in NAMED_SECRET_PATTERNS)
    assert redact_secrets(embedded) == embedded


def test_claim_keeps_submission_order_for_same_priority_and_timestamp(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    try:
        broker = BrokerScheduler(storage, config)
        project_id = "batch-order"
        broker.register_project(sample_project_cfg(project_id))
        run_id = broker.create_or_update_run(project_id=project_id, goal="claim order")["run_id"]
        task_ids = ["zz-first", "aa-second"]
        broker.submit_task_dag(project_id=project_id, run_id=run_id, tasks=[
            sample_task(project_id=project_id, run_id=run_id, task_id=task_id, title=task_id)
            for task_id in task_ids
        ])

        claims = broker.claim_tasks(node_id="node", executor_ids=["local-mock-1"], max_items=2)
        assert [claim["task_spec"]["task_id"] for claim in claims] == task_ids
    finally:
        storage.close()
