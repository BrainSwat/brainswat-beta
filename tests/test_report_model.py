"""Executor model metadata in Worker task reports."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from ma_core.config import WorkerConfig, utc_now_iso
from ma_core.schemas import validate_payload
from ma_git.worktree_manager import HygieneResult
from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.daemon import WorkerDaemon, _ExecutionResult
from ma_worker.harness import VerificationRunOutcome
from ma_worker.workspace_git import PreparedWorktree


@pytest.fixture
def handle(tmp_path):
    invocation = ExecutionInvocation(
        task_id="task-1", attempt_no=1, lease_id="lease-1", worktree_path=tmp_path,
        prompt_file=tmp_path / "prompt.md", output_summary_path=tmp_path / "summary.json",
        artifact_dir=tmp_path,
    )
    return ExecutionHandle("execution-1", "worker-1", invocation, {"session_id": "thread-1"})


@pytest.mark.parametrize("adapter_type,model,effort", [
    (CodexCliAdapter, "configured-codex", "xhigh"),
    (AgyCliOrSdkAdapter, "configured-agy", "high"),
    (CustomCliAdapter, "m" * 129, "e" * 33),
    (CustomCliAdapter, "", ""),
    (CustomCliAdapter, "custom-model", ""),
    (CustomCliAdapter, "", "medium"),
])
def test_worker_reports_configured_model_and_effort(tmp_path, monkeypatch, handle, adapter_type, model, effort):
    options = {"command_template": "example-cli"} if adapter_type is CustomCliAdapter else {}
    adapter = adapter_type(handle.agent_id, model_hint=model, reasoning_effort=effort, **options)
    summary = asyncio.run(adapter.collect_summary(handle))
    assert (summary.model, summary.reasoning_effort) == (model, effort)

    daemon = WorkerDaemon(
        WorkerConfig(node_id="node-1", local_root=tmp_path / "worker"), adapters={adapter.agent_id: adapter},
    )
    monkeypatch.setattr(daemon, "_upload_artifacts_typed", AsyncMock(return_value=[]))
    submit = AsyncMock(return_value={})
    monkeypatch.setattr(daemon, "_submit_report_with_spool", submit)
    monkeypatch.setattr(daemon.workspace, "cleanup_after_report", Mock())
    claim = {
        "lease_id": handle.invocation.lease_id,
        "task_spec": {
            "project_id": "project-1", "run_id": "run-1", "task_id": handle.invocation.task_id,
            "target_agent": adapter.agent_id, "base_commit": "a" * 40, "sandbox_mode": "read-only",
        },
    }
    execution = _ExecutionResult(
        summary=summary, verification=VerificationRunOutcome(all_required_passed=True),
        hygiene=HygieneResult(True, [], True, 0, True), prompt_file=handle.invocation.prompt_file,
        transcript_lines=[], fix_rounds_used=0, failed_status=None, retry_not_before=None,
        usage={"output_tokens": 42, "cost_usd": 0.01},
    )
    result = asyncio.run(daemon._collect_and_publish_deliverable(
        claim, 1, PreparedWorktree(tmp_path, "task-branch", {}), tmp_path, utc_now_iso(), execution,
    ))
    report = result["report"]
    submit.assert_awaited_once_with(report)
    validate_payload("task-report.schema.json", report)
    assert report["metrics"] == {"output_tokens": 42, "cost_usd": 0.01}  # F32
    for field, expected in (("model", model[:128]), ("reasoning_effort", effort[:32])):
        if expected:
            assert report[field] == expected
        else:
            assert field not in report


@pytest.mark.parametrize("rollout_state,expected", [
    ("matching", "actual-model"),
    ("missing", ""),
    ("unreadable", ""),
])
def test_codex_reads_model_from_current_rollout(tmp_path, monkeypatch, handle, rollout_state, expected):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sessions = home / "sessions" / "2026" / "12" / "05"
    sessions.mkdir(parents=True)
    events = [
        {"type": "session_meta", "payload": {"model": "metadata-model"}},
        {"type": "turn_context", "payload": {"model": "actual-model"}},
        {"type": "turn_context", "payload": {"model": "later-model"}},
    ]
    other_event = {"type": "turn_context", "payload": {"model": "other-model"}}
    (sessions / "rollout-other-thread.jsonl").write_text(json.dumps(other_event), encoding="utf-8")
    matching = sessions / f"rollout-2026-12-05-{handle.backend_ref['session_id']}.jsonl"
    if rollout_state == "matching":
        matching.write_text("invalid JSON\n" + "\n".join(map(json.dumps, events)), encoding="utf-8")
    elif rollout_state == "unreadable":
        matching.write_bytes(b"\xff")

    summary = asyncio.run(CodexCliAdapter().collect_summary(handle))
    assert summary.model == expected
    assert summary.reasoning_effort == ""
    assert summary.executor_status == "SUCCESS"
