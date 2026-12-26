"""Batch autonomy through Studio, Brain RPC and MCP, with no executor subprocesses."""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_brain.handoff_policy import build_compact_snapshot, compact_events_response
from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_broker.scheduler import StateConflictError
from ma_broker.scheduling.review import SUGGEST_REVIEW_REASON
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git.integration_merger import MergeOutcome
from ma_git.worktree_manager import ChangedFileStat, HygieneResult
from ma_worker.workspace_git import GitWorkspace

PROJECT = "autonomy"
OWNER = "planner"
WORKER = "local-mock-1"
RPC = "/api/v1/brain"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    cfg = BrokerConfig(data_dir=tmp_path, network_mode="lan", allow_loopback_dev=True)
    app = create_unified_app(cfg, auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    headers = {}
    for brain_id in (OWNER, "other-planner"):
        token = scheduler.create_brain(brain_id, brain_id, [PROJECT])
        headers[brain_id] = {"Authorization": f"Bearer {token}"}
    headers["operator"] = {"Authorization": f"Bearer {app.state.operator_token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            yield scheduler, client, headers
    finally:
        app.state.storage.close()


def _grant_dispatch(scheduler):
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {OWNER: [WORKER]}})


def _task(run_id, task_id, **fields):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=f"Task {task_id}", **fields)


def _claim(scheduler):
    return scheduler.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)


def _task_status(scheduler, run_id, task_id):
    snapshot = scheduler.get_project_snapshot(PROJECT, run_id)
    return next(task["status"] for task in snapshot["tasks_summary"] if task["task_id"] == task_id)


@pytest.mark.anyio
async def test_suggest_approve_and_reject_dag(broker):
    scheduler, client, headers = broker
    owner, operator = headers[OWNER], headers["operator"]
    created = await client.post("/api/live/runs", headers=operator, json={
        "project_id": PROJECT, "title": "Proposed DAG", "autonomy": "suggest", "brain_agent_id": OWNER,
    })
    assert created.status_code == 200, created.text
    run = created.json()["run"]
    assert run["autonomy"] == "suggest"
    run_id = run["run_id"]
    live = f"/api/live/runs/{run_id}"
    _grant_dispatch(scheduler)

    specs = [
        _task(run_id, "root", sandbox_mode="read-only"),
        _task(run_id, "dependent", depends_on=["root"], sandbox_mode="read-only"),
        _task(run_id, "unwanted"),
    ]
    submitted = await client.post(f"{RPC}/runs/{run_id}/dag", headers=owner, json={"project_id": PROJECT, "tasks": specs})
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["queued_task_ids"] == []
    assert _claim(scheduler) == []
    assert (await client.post(f"{live}/approve-dag", headers=owner, json={})).status_code == 401
    assert (await client.post(f"{live}/reject-dag", headers=owner, json={"feedback": "revise"})).status_code == 401
    assert (await client.put(f"{live}/autonomy", headers=owner, json={"autonomy": "full"})).status_code == 401
    mode_change = await client.post(f"{RPC}/runs", headers=owner, json={
        "project_id": PROJECT, "run_id": run_id, "goal": "Proposed DAG", "autonomy": "full",
    })
    assert mode_change.status_code == 403, mode_change.text
    invalid = await client.post(f"{live}/approve-dag", headers=operator, json={"task_ids": ["root", "absent"]})
    assert invalid.status_code == 409
    assert _task_status(scheduler, run_id, "root") == "AWAITING_APPROVAL"

    selected = await client.post(f"{live}/approve-dag", headers=operator, json={"task_ids": ["dependent", "root"]})
    assert selected.status_code == 200, selected.text
    assert selected.json()["queued_task_ids"] == ["root"]
    assert _task_status(scheduler, run_id, "dependent") == "BLOCKED_DEPS"
    for task_id in ("root", "dependent"):
        (claim,) = _claim(scheduler)
        assert claim["task_spec"]["task_id"] == task_id
        scheduler.submit_report(make_report(claim, idempotency_key=task_id))
        assert scheduler.accept_and_merge_task(project_id=PROJECT, task_id=task_id)["merged"]
    assert scheduler.get_run(run_id)["status"] == "ACTIVE"

    cursor = scheduler.get_project_snapshot(PROJECT, run_id)["last_event_seq"]
    rejected = await client.post(f"{live}/reject-dag", headers=operator, json={"feedback": "Narrow the scope"})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["dropped_task_ids"] == ["unwanted"]
    assert _task_status(scheduler, run_id, "unwanted") == "DROPPED"
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    assert _claim(scheduler) == []
    with pytest.raises(StateConflictError, match="requires DAG approval"):
        scheduler.continue_task_session(project_id=PROJECT, task_id="unwanted", message="Run anyway", brain_id=OWNER)

    wait = {"project_id": PROJECT, "timeout_sec": 0, "after_event_seq": cursor,
            "event_types": ["run.dag_rejected"]}
    owner_events = await client.post(f"{RPC}/events/await", headers=owner, json=wait)
    assert owner_events.status_code == 200, owner_events.text
    (event,) = compact_events_response(owner_events.json())["events"]
    assert event["run_id"] == run_id
    assert event["feedback"] == "Narrow the scope"
    for identity in ("other-planner", "operator"):
        peer = await client.post(f"{RPC}/events/await", headers=headers[identity], json=wait)
        assert peer.json()["events"] == []


@pytest.mark.anyio
async def test_approve_all_and_mode_change_does_not_release_pending_tasks(broker):
    scheduler, client, headers = broker
    _grant_dispatch(scheduler)
    run_id = scheduler.create_or_update_run(
        project_id=PROJECT, goal="Propose", brain_id=OWNER, autonomy="suggest",
    )["run_id"]
    live = f"/api/live/runs/{run_id}"
    scheduler.submit_task_dag(
        project_id=PROJECT, run_id=run_id, tasks=[_task(run_id, "pending"), _task(run_id, "cancelled")],
        brain_id=OWNER,
    )
    scheduler.cancel_task(project_id=PROJECT, task_id="cancelled", brain_id=OWNER)
    with pytest.raises(StateConflictError, match="requires DAG approval"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="cancelled", brain_id=OWNER)

    updated = await client.put(f"{live}/autonomy", headers=headers["operator"], json={"autonomy": "full"})
    assert updated.json()["autonomy"] == "full"
    assert _claim(scheduler) == []
    approved = await client.post(f"{live}/approve-dag", headers=headers["operator"], json={})
    assert approved.json()["approved_task_ids"] == ["pending"]
    (claim,) = _claim(scheduler)
    assert claim["task_spec"]["task_id"] == "pending"


@pytest.mark.anyio
async def test_pending_proposal_reserves_scope_until_rejected(broker):
    scheduler, _, _ = broker
    _grant_dispatch(scheduler)
    run_id = scheduler.create_or_update_run(
        project_id=PROJECT, goal="Proposed change", brain_id=OWNER, autonomy="suggest",
    )["run_id"]
    proposal = {**_task(run_id, "proposal"), "scope": {"paths": ["src/**"]}}
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[proposal], brain_id=OWNER)
    manual = {**_task(run_id, "manual"), "scope": {"paths": ["src/app.py"]}}
    result = scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[manual])
    assert result["queued_task_ids"] == ["manual"]
    assert result["scope_overlaps"][0]["other_task_id"] == "proposal"
    assert _claim(scheduler) == []
    scheduler.reject_run_dag(run_id, "Drop this proposal")
    (claim,) = _claim(scheduler)
    assert claim["task_spec"]["task_id"] == "manual"


@pytest.mark.anyio
async def test_a_brain_is_told_which_additions_wait_also_on_a_replay_and_a_follow_up(broker):
    scheduler, client, headers = broker
    _grant_dispatch(scheduler)
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Grow", brain_id=OWNER)["run_id"]

    async def rpc(path, **body):
        response = await client.post(f"{RPC}/{path}", headers=headers[OWNER], json={"project_id": PROJECT, **body})
        assert response.status_code == 200, response.text
        return response.json()

    await rpc(f"runs/{run_id}/dag", tasks=[_task(run_id, "plan", sandbox_mode="read-only")])
    (claim,) = _claim(scheduler)
    scheduler.submit_report(make_report(claim, idempotency_key="plan"))
    assert scheduler.accept_and_merge_task(project_id=PROJECT, task_id="plan", brain_id=OWNER)["merged"]
    assert "awaiting_approval" not in await rpc(f"runs/{run_id}/dag", tasks=[_task(run_id, f"more-{n}") for n in range(3)])

    grown = [_task(run_id, "late-1"), _task(run_id, "late-2")]
    waiting = (await rpc(f"runs/{run_id}/dag", tasks=grown))["awaiting_approval"]
    assert waiting["task_ids"] == ["late-1", "late-2"]
    assert "original plan: 1, added since: 3, waiting now: 2" in waiting["reason"]
    assert (await rpc(f"runs/{run_id}/dag", tasks=grown))["awaiting_approval"] == waiting

    follow_up = await rpc("tasks/plan/continue", message="One more thing")
    assert follow_up["status"] == "AWAITING_APPROVAL"
    assert follow_up["awaiting_approval"]["task_ids"] == [follow_up["task_id"]]
    assert scheduler.continue_task_session(project_id=PROJECT, task_id="plan", message="Mine")["status"] == "QUEUED"

    detail = await client.get("/api/live/tasks/late-1", headers=headers["operator"])
    assert "plan_role" not in detail.json()["task"]
    live = await client.get("/api/live/snapshot", headers=headers["operator"], params={"project_id": PROJECT})
    assert "plan_turn" not in live.json()["snapshot"]["runs"][0]
    assert "plan_turn" not in scheduler.set_run_autonomy(run_id, "semi")


@pytest.mark.parametrize(("mode", "expected_escalation"), [("suggest", True), ("semi", True), ("full", False)])
@pytest.mark.anyio
async def test_risky_merge_and_operator_acceptance(broker, mode, expected_escalation):
    scheduler, client, headers = broker
    scheduler.register_project(sample_project_cfg(PROJECT, escalate_lines=20))
    _grant_dispatch(scheduler)
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Risk", brain_id=OWNER, autonomy=mode)["run_id"]
    result = scheduler.submit_task_dag(
        project_id=PROJECT, run_id=run_id, tasks=[_task(run_id, "risky")], brain_id=OWNER,
    )
    assert result["queued_task_ids"] == ([] if mode == "suggest" else ["risky"])
    if mode == "suggest":
        scheduler.approve_run_dag(run_id)
    (claim,) = _claim(scheduler)
    report = make_report(claim, idempotency_key="risky")
    hygiene = HygieneResult(True, [], True, 0, True, changed_files=[
        ChangedFileStat("check.yml", "R", 18, 2, previous_path=".github/workflows/check.yml"),
        ChangedFileStat("old.py", "D", 0, 1),
    ], total_additions=18, total_deletions=3)
    report["git"] = GitWorkspace.git_report("HEAD", claim["branch"], "HEAD", True, hygiene)
    scheduler.submit_report(report)
    accept = f"{RPC}/tasks/risky/accept"
    reasons = [
        "Touches high-risk path '.github/workflows/check.yml'",
        "Deletes file 'old.py'",
        "Diff size 21 exceeds escalation threshold 20",
    ]
    if mode == "suggest":
        reasons = [SUGGEST_REVIEW_REASON, *reasons]
    with patch("ma_broker.scheduling.review.accept_and_merge_branch",
               return_value=MergeOutcome(merged=True, integration_commit="merged-head")) as merge:
        response = await client.post(accept, headers=headers[OWNER], json={"project_id": PROJECT})
        assert response.status_code == 200, response.text
        if expected_escalation:
            assert response.json() == {"merged": False, "status": "NEEDS_OPERATOR", "reasons": reasons}
            merge.assert_not_called()
            replay = await client.post(accept, headers=headers[OWNER], json={"project_id": PROJECT})
            assert replay.json() == response.json()
            events = scheduler.list_task_events("risky")
            assert [e["payload"]["reasons"] for e in events if e["event_type"] == "task.escalated"] == [reasons]

            live = await client.get("/api/live/snapshot", headers=headers["operator"], params={"project_id": PROJECT})
            (run,) = live.json()["snapshot"]["runs"]
            assert run["autonomy"] == mode
            (task,) = run["tasks"]
            assert task["needs_operator"] is True
            assert task["escalation_reasons"] == reasons

            snapshot = await client.get(f"{RPC}/projects/{PROJECT}/snapshot", headers=headers[OWNER])
            compact = build_compact_snapshot(snapshot.json())
            assert compact["active_run"]["autonomy"] == mode
            assert compact["tasks"][0]["needs_operator"] is True
            assert compact["tasks"][0]["escalation_reasons"] == reasons

            response = await client.post("/api/live/tasks/risky/accept", headers=headers["operator"],
                                         json={"project_id": PROJECT})

        assert response.json()["merged"] is True
        merge.assert_called_once()

    detail = await client.get("/api/live/tasks/risky", headers=headers["operator"])
    assert detail.json()["task"]["needs_operator"] is False
    assert detail.json()["task"]["escalation_reasons"] == []


@pytest.mark.anyio
async def test_suggest_leaves_even_low_risk_work_to_the_operator(broker):
    scheduler, _, _ = broker
    _grant_dispatch(scheduler)
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Small", brain_id=OWNER, autonomy="suggest")["run_id"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[_task(run_id, "small")], brain_id=OWNER)
    scheduler.approve_run_dag(run_id)
    (claim,) = _claim(scheduler)
    scheduler.submit_report(make_report(claim, idempotency_key="small"))
    # docs/12 §5.1: at the suggest level the operator reviews, so the work waits in their inbox from the start.
    assert [(i["kind"], i["task_id"]) for i in scheduler.get_operator_inbox(PROJECT)["items"]] == [("review", "small")]
    with patch("ma_broker.scheduling.review.accept_and_merge_branch") as merge:
        result = scheduler.accept_and_merge_task(project_id=PROJECT, task_id="small", brain_id=OWNER)
    assert result == {"merged": False, "status": "NEEDS_OPERATOR", "reasons": [SUGGEST_REVIEW_REASON]}
    merge.assert_not_called()


@pytest.mark.anyio
async def test_semi_allows_low_risk_refactor_at_default_threshold(broker):
    scheduler, _, _ = broker
    _grant_dispatch(scheduler)
    run = scheduler.create_or_update_run(project_id=PROJECT, goal="Refactor", brain_id=OWNER)
    assert run["autonomy"] == "semi"
    spec = _task(run["run_id"], "refactor")
    spec["task_type"] = "REFACTOR"
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run["run_id"], tasks=[spec], brain_id=OWNER)
    (claim,) = _claim(scheduler)
    report = make_report(claim, idempotency_key="refactor")
    report["git"]["changed_files"] = [{"path": "app.py", "change_type": "M", "additions": 200, "deletions": 200}]
    report["git"]["diff_stats"] = {"files_changed": 1, "total_additions": 200, "total_deletions": 200}
    scheduler.submit_report(report)
    with patch("ma_broker.scheduling.review.accept_and_merge_branch",
               return_value=MergeOutcome(merged=True, integration_commit="merged-head")):
        assert scheduler.accept_and_merge_task(project_id=PROJECT, task_id="refactor", brain_id=OWNER)["merged"]


@pytest.mark.anyio
async def test_mcp_updates_autonomy_and_preserves_it_when_omitted(broker):
    scheduler, _, _ = broker
    mcp = create_mcp_server(BrokerBrainClient(scheduler=scheduler))
    args = {"project_id": PROJECT, "goal": "MCP run", "run_id": "mcp-run"}

    async def call(**kwargs):
        result = await mcp.call_tool("create_or_update_run", {**args, **kwargs})
        return json.loads(result.content[0].text)

    assert (await call(autonomy="suggest"))["autonomy"] == "suggest"
    assert (await call(autonomy="full"))["autonomy"] == "full"
    assert (await call())["autonomy"] == "full"


def test_legacy_migration_defaults_to_semi_and_preserves_existing_rows(tmp_path):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, goal TEXT, base_branch TEXT,
                base_commit TEXT, status TEXT, auto_merge_low_risk INTEGER, total_attempts INTEGER,
                consecutive_failures INTEGER, paused_reason TEXT, started_at TEXT, finished_at TEXT,
                owner_brain_id TEXT
            );
            INSERT INTO runs (run_id, project_id, status, owner_brain_id)
            VALUES ('legacy-run', 'autonomy', 'ACTIVE', 'planner');
        """)
    storage = BrokerStorage(db_path)
    try:
        row = storage.query_one("SELECT autonomy, status, owner_brain_id FROM runs WHERE run_id = 'legacy-run'")
        assert row == {"autonomy": "semi", "status": "ACTIVE", "owner_brain_id": OWNER}
    finally:
        storage.close()


@pytest.mark.anyio
async def test_a_task_waits_for_one_of_another_batch(broker):
    """It is queued once that one is accepted, whether it was submitted before, after, or approved by the operator."""
    scheduler, client, headers = broker
    _grant_dispatch(scheduler)
    runs = []
    for title in ("First", "Second"):
        created = await client.post("/api/live/runs", headers=headers["operator"], json={
            "project_id": PROJECT, "title": title, "autonomy": "semi", "brain_agent_id": OWNER,
        })
        assert created.status_code == 200, created.text
        runs.append(created.json()["run"]["run_id"])
    first, second = runs
    scheduler.submit_task_dag(project_id=PROJECT, run_id=first, tasks=[_task(first, "root", sandbox_mode="read-only")])
    waits = _task(second, "waits", depends_on=["root"], sandbox_mode="read-only")
    assert scheduler.submit_task_dag(project_id=PROJECT, run_id=second, tasks=[waits])["queued_task_ids"] == []
    assert _task_status(scheduler, second, "waits") == "BLOCKED_DEPS"
    (claim,) = _claim(scheduler)
    scheduler.submit_report(make_report(claim, idempotency_key="root"))
    scheduler.accept_and_merge_task(project_id=PROJECT, task_id="root")
    assert _task_status(scheduler, second, "waits") == "QUEUED"
    later = _task(second, "later", depends_on=["root"], sandbox_mode="read-only")
    assert scheduler.submit_task_dag(project_id=PROJECT, run_id=second, tasks=[later])["queued_task_ids"] == ["later"]
