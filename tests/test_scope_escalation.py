"""Scope overrides at the Brain, automatic merge, and Studio review entry points."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest
from helpers import make_report, sample_project_cfg, sample_task

from ma_brain.mcp_server import BrokerBrainClient, create_mcp_server
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app
from ma_git.integration_merger import MergeOutcome


PROJECT = "scope-escalation"
BRAIN = "planner"
WORKER = "local-mock-1"
TASK = "change"
ACCEPT = f"/api/v1/brain/tasks/{TASK}/accept"
OUTSIDE = ["tests/test_app.py", "tools/check.py"]

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def broker(tmp_path, anyio_backend):
    config = BrokerConfig(data_dir=tmp_path, network_mode="lan", allow_loopback_dev=True)
    app = create_unified_app(config, auto_seed_project=False)
    scheduler = app.state.scheduler
    scheduler.register_project(sample_project_cfg(PROJECT))
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: [WORKER]}})
    token = scheduler.create_brain(BRAIN, BRAIN, [PROJECT])
    headers = {
        BRAIN: {"Authorization": f"Bearer {token}"},
        "operator": {"Authorization": f"Bearer {app.state.operator_token}"},
    }
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://broker") as client:
            yield scheduler, client, headers
    finally:
        app.state.storage.close()


@pytest.fixture
def merge():
    with patch("ma_broker.scheduling.review.accept_and_merge_branch",
               return_value=MergeOutcome(merged=True, integration_commit="merged-head")) as merge_branch:
        yield merge_branch


def _report(
    scheduler, *, autonomy="full", auto_merge=False, scope=True, outside=None,
    task_type="IMPLEMENT", sandbox_mode="workspace-write",
):
    outside = OUTSIDE if outside is None else outside
    run_id = scheduler.create_or_update_run(
        project_id=PROJECT, goal="Check scope", brain_id=BRAIN, autonomy=autonomy, auto_merge_low_risk=auto_merge,
    )["run_id"]
    spec = sample_task(project_id=PROJECT, run_id=run_id, task_id=TASK, title="Change application",
                       scope_paths=["src/**"], sandbox_mode=sandbox_mode)
    spec["task_type"] = task_type
    if not scope:
        del spec["scope"]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[spec], brain_id=BRAIN if scope else None)
    if autonomy == "suggest":
        scheduler.approve_run_dag(run_id)
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[WORKER], max_items=1)
    report = make_report(claim, idempotency_key=TASK)
    report["scope_check"] = {"declared": ["src/**"], "outside": outside}
    if sandbox_mode != "read-only":
        paths = outside or ["src/app.py"]
        report["git"]["changed_files"] = [
            {"path": path, "change_type": "M", "additions": 1, "deletions": 0} for path in paths
        ]
        report["git"]["diff_stats"] = {
            "files_changed": len(paths), "total_additions": len(paths), "total_deletions": 0,
        }
    return report


def _events(scheduler, event_type):
    return [event for event in scheduler.list_task_events(TASK) if event["event_type"] == event_type]


def _scope_overrides(scheduler):
    return [event for event in _events(scheduler, "task.escalated") if event["payload"].get("kind") == "scope_override"]


# Not suggest: there the operator reviews and merges, whatever reason the Brain gives (B124, tests/test_autonomy.py).
@pytest.mark.parametrize("autonomy", ["full", "semi"])
async def test_brain_requires_scope_override_reason(broker, merge, autonomy):
    scheduler, client, headers = broker
    report = _report(scheduler, autonomy=autonomy)
    scheduler.submit_report(report)
    request = {"project_id": PROJECT}
    for reason_fields in ({}, {"scope_override_reason": " \t\n "}):
        response = await client.post(ACCEPT, headers=headers[BRAIN], json={**request, **reason_fields})
        assert response.status_code == 200, response.text
        blocked = response.json()
        assert blocked["status"] == "NEEDS_DECISION"
        assert blocked["merged"] is False
        for path in OUTSIDE:
            assert any(path in reason for reason in blocked["reasons"])
    invalid = await client.post(ACCEPT, headers=headers[BRAIN], json={**request, "scope_override_reason": True})
    assert invalid.status_code == 400, invalid.text
    merge.assert_not_called()
    assert scheduler.storage.query_one("SELECT status FROM tasks WHERE task_id = ?", (TASK,))["status"] == "IN_REVIEW"
    assert not _scope_overrides(scheduler)
    assert len(_events(scheduler, "task.escalated")) == 1

    reason = "The regression test and check script belong with the fix."
    accepted = await client.post(ACCEPT, headers=headers[BRAIN], json={**request, "scope_override_reason": reason})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["merged"] is True
    replay = await client.post(ACCEPT, headers=headers[BRAIN], json=request)
    assert replay.json()["already_accepted"] is True
    merge.assert_called_once()
    (event,) = _scope_overrides(scheduler)
    assert event["actor"] == {"kind": "claude_brain", "id": BRAIN}
    assert event["payload"] == {"kind": "scope_override", "reason": reason, "files": OUTSIDE}


@pytest.mark.parametrize("task_type", ["IMPLEMENT", "REFACTOR"])
async def test_auto_merge_sends_out_of_scope_task_to_operator_inbox(broker, merge, task_type):
    scheduler, client, headers = broker
    report = _report(scheduler, auto_merge=True, task_type=task_type)
    submitted = scheduler.submit_report(report)
    assert submitted["task_status"] == "IN_REVIEW"
    assert submitted["needs_operator"] is True
    assert scheduler.submit_report(report) == submitted

    blocked = scheduler.accept_and_merge_task(
        project_id=PROJECT, task_id=TASK, auto_merge=True, scope_override_reason="Cannot override automatically",
    )
    assert blocked == {"merged": False, "status": "NEEDS_DECISION", "reasons": submitted["reasons"]}
    merge.assert_not_called()
    (event,) = _events(scheduler, "task.escalated")
    assert event["actor"]["kind"] == "broker"
    assert not _scope_overrides(scheduler)

    inbox = await client.get("/api/live/inbox", headers=headers["operator"], params={"project_id": PROJECT})
    assert inbox.status_code == 200, inbox.text
    (item,) = [item for item in inbox.json()["items"] if item["task_id"] == TASK]
    assert item["kind"] == "review"
    assert item["needs_operator"] is True
    assert item["escalation_reasons"] == submitted["reasons"]


@pytest.mark.parametrize(("endpoint", "reason"), [
    (f"/api/live/tasks/{TASK}/accept", None),
    (f"/api/live/tasks/{TASK}/accept", "Approved with the regression coverage"),
    (ACCEPT, None),
])
async def test_operator_can_accept_out_of_scope_task(broker, merge, endpoint, reason):
    scheduler, client, headers = broker
    scheduler.submit_report(_report(scheduler))
    request = {"project_id": PROJECT}
    if reason is not None:
        request["scope_override_reason"] = reason
    accepted = await client.post(endpoint, headers=headers["operator"], json=request)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["merged"] is True
    merge.assert_called_once()
    (event,) = _scope_overrides(scheduler)
    assert event["actor"] == {"kind": "human", "id": "operator"}
    assert event["payload"] == {"kind": "scope_override", "reason": reason or "operator", "files": OUTSIDE}


async def test_mcp_acceptance_forwards_scope_override_reason(broker, merge):
    scheduler, _, headers = broker
    scheduler.submit_report(_report(scheduler))
    token = headers[BRAIN]["Authorization"].removeprefix("Bearer ")
    mcp = create_mcp_server(BrokerBrainClient(scheduler=scheduler, token=token))
    request = {"project_id": PROJECT, "task_id": TASK}
    blocked = await mcp.call_tool("accept_and_merge_task", request)
    assert json.loads(blocked.content[0].text)["status"] == "NEEDS_DECISION"
    merge.assert_not_called()
    reason = "Include the check script so the fix can be verified."
    accepted = await mcp.call_tool("accept_and_merge_task", {**request, "scope_override_reason": reason})
    assert json.loads(accepted.content[0].text)["merged"] is True
    merge.assert_called_once()
    (event,) = _scope_overrides(scheduler)
    assert event["actor"] == {"kind": "claude_brain", "id": BRAIN}
    assert event["payload"] == {"kind": "scope_override", "reason": reason, "files": OUTSIDE}


@pytest.mark.parametrize("case", ["within-scope", "unscoped", "read-only"])
async def test_auto_merge_preserves_acceptance_without_applicable_scope_violation(broker, merge, case):
    scheduler, _, _ = broker
    read_only = case == "read-only"
    report = _report(
        scheduler, auto_merge=True, scope=case != "unscoped", outside=[] if case == "within-scope" else OUTSIDE,
        task_type="REVIEW" if read_only else "IMPLEMENT", sandbox_mode="read-only" if read_only else "workspace-write",
    )
    submitted = scheduler.submit_report(report)
    assert submitted["auto_merged"] is True
    assert submitted["task_status"] == "ACCEPTED"
    assert merge.call_count == (0 if read_only else 1)
    assert not _events(scheduler, "task.escalated")


# --- B162: the reviewer is told at submission, before accepting ---------------------------------------------

async def test_submission_names_the_files_outside_the_scope(broker):
    scheduler, client, headers = broker
    outside = [f"tools/extra_{n}.py" for n in range(7)]
    # Suggest level: the operator reviews, so the task is in their inbox.
    scheduler.submit_report(_report(scheduler, autonomy="suggest", outside=outside))
    (event,) = _events(scheduler, "task.submitted")
    assert "7 changed file(s) are outside its declared scope" in event["summary"]
    assert "all gates green" not in event["summary"]
    digest = event["payload"]["digest"]
    # Names only, and capped: every event is read by a Brain (invariant 4, token budget).
    assert (digest["scope_outside_count"], digest["scope_outside_files"]) == (7, outside[:5])
    assert digest["gate_failures"] == []  # still a report that passed: the interception rules did not change

    (item,) = [i for i in scheduler.get_operator_inbox(PROJECT)["items"] if i.get("kind") == "review"]
    assert item["scope_outside"] == {"count": 7, "files": outside[:5]}

    detail = (await client.get(f"/api/live/tasks/{TASK}", headers=headers["operator"])).json()
    assert detail["attempts"][0]["scope_outside"] == outside


@pytest.mark.parametrize("fields", [
    {"outside": []},
    {"scope": False},
    {"sandbox_mode": "read-only"},
    {"task_type": "REVIEW", "sandbox_mode": "read-only"},
])
async def test_submission_text_is_unchanged_when_the_scope_gate_does_not_apply(broker, fields):
    """The same rule as the accept gate decides: nothing is said where accepting would not ask either."""
    scheduler, client, headers = broker
    scheduler.submit_report(_report(scheduler, **fields))
    (event,) = _events(scheduler, "task.submitted")
    assert event["summary"].endswith("submitted with all gates green; awaiting review")
    assert "scope_outside_files" not in event["payload"]["digest"]
    detail = (await client.get(f"/api/live/tasks/{TASK}", headers=headers["operator"])).json()
    assert "scope_outside" not in detail["attempts"][0]
