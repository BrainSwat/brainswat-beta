"""Shared helpers for CLI fixtures and Broker test payloads."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch


DISCOVERED_EXECUTOR_CLIS = ("agy", "claude", "codex", "dsh", "aider", "cursor-agent", "agent", "codebuddy")

# What the Worker reports of an executor that holds every permission level, as the mock one does. Without it an executor
# counts as an old Worker's, whose tasks wait until the operator accepts that its limits are unknown.
NO_GAPS: dict[str, list[str]] = {"read": [], "edit": [], "edit_net": [], "full": []}


def mock_executor(agent_id: str = "local-mock-1") -> dict[str, Any]:
    """An entry of a Worker registration's `executors`."""
    return {
        "agent_id": agent_id, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
        "capabilities": ["code_edit"], "max_concurrency": 8, "current_load": 0, "permission_gaps": NO_GAPS,
    }


@contextmanager
def python_cli(script: Path, *, name: str | None = None) -> Iterator[None]:
    """Launch a CLI fixture as a real subprocess without relying on executable shebangs."""
    spawn = asyncio.create_subprocess_exec
    find = shutil.which
    script_path = str(script)

    async def launch(executable: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        if executable == script_path:
            return await spawn(sys.executable, "-X", "utf8", script_path, *args, **kwargs)
        return await spawn(executable, *args, **kwargs)

    def which(command: str, *args: Any, **kwargs: Any) -> str | None:
        if command == name:
            return script_path
        return find(command, *args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(asyncio, "create_subprocess_exec", launch))
        if name is not None:
            stack.enter_context(patch.object(shutil, "which", which))
        yield


def sample_project_cfg(project_id: str = "demo", **guardrail_overrides: Any) -> dict:
    guardrails = {
        "default_task_timeout_sec": 300,
        "lease_ttl_sec": 60,
        "local_fix_rounds": 2,
        "max_retries_per_task": 3,
        "max_consecutive_failures": 2,
        "max_total_attempts_per_run": 20,
        "max_run_duration_sec": 3600,
    }
    guardrails.update(guardrail_overrides)
    return {
        "schema_version": "1.0",
        "project_id": project_id,
        "name": "Demo Project",
        "git": {
            "bare_repo_url": f"http://127.0.0.1/git/{project_id}.git",
            "protected_branches": ["main", "master"],
            "integration_branch": "agent/integration",
        },
        "guardrails": guardrails,
    }


def sample_task(
    *,
    project_id: str,
    run_id: str,
    task_id: str,
    title: str,
    target_agent: str = "local-mock-1",
    depends_on: list[str] | None = None,
    sandbox_mode: str = "workspace-write",
    verify_cmd: str = "python -m pytest -q",
    scope_paths: list[str] | None = None,
    permission_level: str | None = None,
) -> dict:
    # A specific scope per task (F57: a Brain's writable tasks need one), disjoint so tasks never queue on each other.
    return {
        "schema_version": "1.0",
        "project_id": project_id,
        "run_id": run_id,
        "task_id": task_id,
        "title": title,
        "task_type": "IMPLEMENT",
        "priority": 60,
        "target_agent": target_agent,
        "depends_on": depends_on or [],
        "sandbox_mode": sandbox_mode,
        "scope": {"paths": scope_paths if scope_paths is not None else [f"sample/{task_id}/**"]},
        "objective": {
            "summary": f"Implement {title}",
            "acceptance_criteria": ["All unit tests pass"],
        },
        "verification": {
            "commands": [
                {"name": "unit-tests", "cmd": verify_cmd, "required": True, "timeout_sec": 60}
            ]
        },
        **({"permission_level": permission_level} if permission_level else {}),
    }


def passing_result(name: str = "unit-tests", cmd: str = "python -m pytest -q") -> dict:
    return {
        "name": name,
        "cmd": cmd,
        "required": True,
        "passed": True,
        "exit_code": 0,
        "duration_ms": 10,
        "output_tail": "1 passed",
    }


def make_report(
    claim: dict,
    *,
    idempotency_key: str,
    status: str = "SUCCESS",
    verification_results: list[dict] | None = None,
    summary: str = "done",
) -> dict:
    """A TaskReport for a claim returned by `BrokerScheduler.claim_tasks`."""
    spec = claim["task_spec"]
    return {
        "schema_version": "1.0",
        # Prefix so short test labels meet the schema's minimum key length.
        "idempotency_key": f"idem-test-{idempotency_key}",
        "project_id": spec["project_id"],
        "run_id": spec["run_id"],
        "task_id": spec["task_id"],
        "attempt_no": claim["attempt_no"],
        "lease_id": claim["lease_id"],
        "agent_id": spec["target_agent"],
        "status": status,
        "started_at": "2026-12-02T00:00:00Z",
        "finished_at": "2026-12-02T00:01:00Z",
        "git": {
            "base_commit": "HEAD",
            "branch": claim["branch"],
            "head_commit": "HEAD",
            "pushed": True,
            "changed_files": [],
            "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0},
        },
        "verification_results": [passing_result()] if verification_results is None else verification_results,
        "hygiene_checks": {"path_policy_passed": True, "secret_scan_passed": True, "diff_size_passed": True},
        "summary": summary,
    }


SAMPLE_STUDIO_STATE = Path(__file__).resolve().parent / "fixtures" / "studio_sample_state.json"


def sample_studio_state() -> dict[str, Any]:
    """A hand-built topology (four agents, two canvases) for compiler, policy and sync tests; not shipped."""
    return json.loads(SAMPLE_STUDIO_STATE.read_text(encoding="utf-8"))
