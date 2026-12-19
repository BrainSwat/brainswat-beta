"""B14b Studio dispatch, TaskSpec amendments and task-only merge verification."""

from __future__ import annotations

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git.worktree_manager import WorktreeManager


PROJECT = "demo"
AGENT = "local-mock-1"
COMMAND = {
    "name": "smoke",
    "cmd": "python -m unittest",
    "cwd_relative": "tests",
    "timeout_sec": 60,
    "required": True,
}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Verify Studio tasks")["run_id"]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            yield client, scheduler, run_id
    finally:
        app.state.storage.close()


async def test_project_default_verification_commands(live):
    client, scheduler, _ = live
    path = f"/api/live/projects/{PROJECT}/default-verification"
    response = await client.put(path, json={"commands": [COMMAND]})
    assert response.status_code == 200, response.text
    assert response.json() == {"project_id": PROJECT, "default_verification_commands": [COMMAND]}

    invalid = await client.put(path, json={"commands": [{**COMMAND, "timeout_sec": 1}]})
    assert invalid.status_code == 400
    for endpoint in ("/api/live/status", "/api/live/snapshot"):
        response = await client.get(endpoint)
        (project,) = response.json()["projects"]
        assert project["config"]["default_verification_commands"] == [COMMAND]

    response = await client.put(path, json={"commands": []})
    assert response.status_code == 200, response.text
    assert response.json()["default_verification_commands"] is None
    assert "default_verification_commands" not in scheduler.get_project(PROJECT)["config"]


async def test_only_manual_dispatch_requires_confirmation_for_empty_verification(live):
    client, scheduler, run_id = live
    path = f"/api/live/runs/{run_id}/tasks"
    body = {"title": "Manual dispatch", "target_agent": AGENT, "task_id": "manual"}
    settings = await client.put(f"/api/live/projects/{PROJECT}/default-verification", json={"commands": [COMMAND]})
    assert settings.status_code == 200

    for request in (body, {**body, "verify_cmd": "  "},
                    {**body, "verification": {"commands": []}, "allow_empty_verification": "true"}):
        rejected = await client.post(path, json=request)
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "No verification commands: the Harness cannot decide whether the task passed"
    assert scheduler.storage.query_one("SELECT task_id FROM tasks WHERE task_id = 'manual'") is None

    confirmed = await client.post(path, json={**body, "allow_empty_verification": True})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["task"]["verification"]["commands"] == []
    assert confirmed.json()["task"]["verification"]["allow_empty"] is True  # B67: the choice is persisted
    with_commands = await client.post(
        path, json={**body, "task_id": "structured", "verification": {"commands": [COMMAND]}},
    )
    assert with_commands.status_code == 200, with_commands.text
    assert with_commands.json()["task"]["verification"]["commands"] == [COMMAND]
    assert "allow_empty" not in with_commands.json()["task"]["verification"]

    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id="brain-task", title="Brain dispatch")
    spec["verification"]["commands"] = []
    brain = await client.post(f"/api/v1/brain/runs/{run_id}/dag", json={"project_id": PROJECT, "tasks": [spec]})
    assert brain.status_code == 200, brain.text
    assert brain.json()["task_ids"] == ["brain-task"]
    stored = scheduler.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = 'brain-task'")
    assert scheduler.storage.loads(stored["spec_json"])["verification"]["commands"] == [COMMAND]


@pytest.mark.parametrize("command", ["python -V\n", "\rpython -V", "\n"])
async def test_studio_legacy_verify_cmd_preserves_newlines_for_admission(live, command):
    client, scheduler, run_id = live
    response = await client.post(f"/api/live/runs/{run_id}/tasks", json={
        "title": "Legacy command", "target_agent": AGENT, "task_id": "legacy",
        "verify_cmd": command, "allow_empty_verification": True,
    })
    assert response.status_code == 400
    assert "Task 'legacy' check 'verify'" in response.json()["detail"]
    assert "Split lines" in response.json()["detail"]
    assert scheduler.storage.query_one("SELECT 1 FROM tasks WHERE task_id = 'legacy'") is None


async def test_studio_dispatch_preserves_scope_warning_and_conflict_status(live):
    client, _, run_id = live
    body = {
        "title": "Broad scope", "target_agent": AGENT, "task_id": "wide",
        "verification": {"commands": [COMMAND]}, "scope": {"paths": ["**/*"]},
    }
    path = f"/api/live/runs/{run_id}/tasks"
    dispatched = await client.post(path, json=body)
    assert dispatched.status_code == 200, dispatched.text
    assert dispatched.json()["task"]["scope"] == body["scope"]
    (warning,) = dispatched.json()["dag"]["warnings"]
    assert "'wide'" in warning and "scope.paths" in warning and "directories or files" in warning
    conflict = await client.post(path, json={**body, "title": "Different specification"})
    assert conflict.status_code == 409


async def test_broker_rejects_empty_verification_without_project_defaults(live):
    """B67: with no project defaults, an empty task is refused unless it explicitly allows no checks."""
    client, scheduler, run_id = live
    empty = sample_task(project_id=PROJECT, run_id=run_id, task_id="no-checks", title="No checks")
    empty["verification"]["commands"] = []
    fine = sample_task(project_id=PROJECT, run_id=run_id, task_id="has-checks", title="Has checks")
    for submit in (
        lambda: scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[fine, dict(empty)]),
        lambda: scheduler.validate_task_dag(project_id=PROJECT, run_id=run_id, tasks=[empty]),
    ):
        with pytest.raises(ValueError, match="'no-checks' has no verification commands.*default verification commands"):
            submit()
    assert scheduler.storage.query_one("SELECT 1 FROM tasks") is None, "the whole submission is refused"
    rejected = await client.post(f"/api/v1/brain/runs/{run_id}/dag", json={"project_id": PROJECT, "tasks": [empty]})
    assert rejected.status_code == 400 and "default verification commands" in rejected.text

    empty["verification"]["allow_empty"] = True
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[empty])
    stored = scheduler.storage.query_one("SELECT spec_json FROM tasks WHERE task_id = 'no-checks'")
    assert scheduler.storage.loads(stored["spec_json"])["verification"]["commands"] == []


@pytest.mark.parametrize(("action", "accepted"), [("retry", False), ("continue", False), ("continue", True)])
async def test_studio_recovery_can_amend_verification(live, action, accepted):
    client, scheduler, run_id = live
    spec = sample_task(
        project_id=PROJECT, run_id=run_id, task_id="original", title="Original task", sandbox_mode="read-only",
    )
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec])
    if accepted:
        (claim,) = scheduler.claim_tasks(node_id="node-1", executor_ids=[AGENT])
        scheduler.submit_report(make_report(claim, idempotency_key="original-accepted"))
        scheduler.accept_and_merge_task(project_id=PROJECT, task_id="original")
    else:
        scheduler.cancel_task(project_id=PROJECT, task_id="original")

    path = f"/api/live/tasks/original/{action}"
    body = {"project_id": PROJECT, "message": "Verify the updated task", "feedback": "Verify the updated task"}
    verification = {"commands": [COMMAND], "require_clean_git_diff": True}
    invalid = await client.post(path, json={**body, "spec_patch": {"verification": {"commands": [{}]}}})
    assert invalid.status_code == 400
    rejected = await client.post(path, json={
        **body, "spec_patch": {
            "verification": {"commands": [{**COMMAND, "cmd": "python -V\n", "required": False}]},
        },
    })
    assert rejected.status_code == 400
    assert "check 'smoke'" in rejected.json()["detail"]
    assert "Split lines" in rejected.json()["detail"]
    row = scheduler.storage.query_one("SELECT status, attempt_no, spec_json FROM tasks WHERE task_id = 'original'")
    assert row["status"] == ("ACCEPTED" if accepted else "CANCELLED")
    assert row["attempt_no"] == 1
    assert scheduler.storage.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == 1
    assert scheduler.storage.loads(row["spec_json"])["verification"] == spec["verification"]

    updated = await client.post(path, json={**body, "spec_patch": {"verification": verification}})
    assert updated.status_code == 200, updated.text
    task_id = updated.json()["task_id"]
    assert (task_id != "original") == accepted
    (claim,) = scheduler.claim_tasks(node_id="node-1", executor_ids=[AGENT])
    assert claim["task_spec"]["task_id"] == task_id
    assert claim["task_spec"]["verification"] == verification


@pytest.mark.parametrize("has_task_commands", [True, False])
async def test_post_merge_verification_can_use_only_the_task_commands(live, tmp_path, has_task_commands):
    client, scheduler, run_id = live
    path = f"/api/live/projects/{PROJECT}/post-merge-verification"
    settings = {"commands": [], "include_task_commands": True}
    enabled = await client.put(path, json=settings)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["post_merge_verification"] == settings

    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id="merge-task", title="Merge task")
    if not has_task_commands:
        spec["verification"].update(commands=[], allow_empty=True)
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec])
    (claim,) = scheduler.claim_tasks(node_id="node-1", executor_ids=[AGENT])
    manager = WorktreeManager(tmp_path / "repos", tmp_path / "worktrees")
    worktree, branch = manager.prepare_worktree(
        project_id=PROJECT, remote_url=str(scheduler.config.bare_repos_dir / f"{PROJECT}.git"),
        task_id="merge-task", attempt_no=claim["attempt_no"], agent_id=AGENT,
        base_commit=claim["task_spec"]["base_commit"],
    )
    (worktree / "change.txt").write_text("Verified change\n", encoding="utf-8")
    head, pushed = manager.commit_and_push(
        wt_path=worktree, branch=branch, task_id="merge-task", agent_id=AGENT, title=spec["title"],
    )
    report = make_report(claim, idempotency_key="task-only-merge")
    if not has_task_commands:
        report["verification_results"] = []
    report["git"].update(head_commit=head, pushed=pushed)
    scheduler.submit_report(report)

    before = scheduler.get_project(PROJECT)["integration_commit"]
    pending = scheduler.accept_and_merge_task(project_id=PROJECT, task_id="merge-task")
    if has_task_commands:
        assert pending["status"] == "MERGE_VERIFYING"
        assert scheduler.get_project(PROJECT)["integration_commit"] == before
        check = scheduler.storage.query_one("SELECT diag_id FROM merge_checks WHERE check_id = ?", (pending["check_id"],))
        diag_id = check["diag_id"]
        diagnostic = scheduler.get_diagnostic(diag_id)
        assert diagnostic["payload"]["commands"] == spec["verification"]["commands"]
        scheduler.record_diagnostic_result(diag_id=diag_id, result={
            "status": "PASSED", "checks": [{"name": "unit-tests", "passed": True, "exit_code": 0, "detail": ""}],
        })
        assert scheduler.get_project(PROJECT)["integration_commit"] == diagnostic["payload"]["commit"]
    else:
        assert pending["merged"] is True
        assert scheduler.get_project(PROJECT)["integration_commit"] != before
        assert scheduler.storage.query_one("SELECT 1 FROM merge_checks") is None

    disabled = await client.put(path, json={"commands": [], "include_task_commands": False})
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["post_merge_verification"] is None
