"""A queued attempt can be revised until a Worker claims it."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.brains import BrainOwnershipError
from ma_broker.scheduling.common import PolicyViolationError, StateConflictError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.verification_commands import VerificationCommandError


PROJECT = "queued-revision"
ORIGINAL_AGENT = "local-mock-1"
NEXT_AGENT = "local-mock-2"


@pytest.fixture
def broker(tmp_path):
    config = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    scheduler = BrokerScheduler(storage, config)
    scheduler.register_project(sample_project_cfg(PROJECT))
    run_id = scheduler.create_or_update_run(project_id=PROJECT, goal="Revise unclaimed tasks")["run_id"]
    try:
        yield scheduler, run_id
    finally:
        storage.close()


def task(run_id, task_id="candidate", **kwargs):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=task_id, **kwargs)


def stored(scheduler, task_id="candidate"):
    row = scheduler.storage.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    assert row is not None
    return row


def test_revision_preserves_attempt_and_budget_and_claim_uses_amended_spec(broker):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    scheduler.trip_circuit_breaker(project_id=PROJECT, run_id=run_id, reason="Pause before revising")
    before = stored(scheduler)
    run_before = scheduler.get_run(run_id)
    last_seq = scheduler.list_events_since(project_id=PROJECT)[-1]["seq"]
    verification = {"commands": [{"name": "smoke", "cmd": "python -V", "required": True, "timeout_sec": 60}]}

    result = scheduler.retry_failed_task(
        project_id=PROJECT, task_id="candidate", feedback="Use the new check",
        spec_patch={"objective_append": "Exercise the queue path.", "verification": verification},
    )

    assert result["in_place"] is True
    assert (result["status"], result["attempt_no"], result["new_attempt_no"]) == ("QUEUED", 1, 1)
    after = stored(scheduler)
    assert (after["attempt_no"], after["max_retries"]) == (before["attempt_no"], before["max_retries"])
    assert scheduler.get_run(run_id) == run_before
    assert scheduler.get_project(PROJECT)["circuit_state"] == "OPEN"
    events = [event for event in scheduler.list_events_since(project_id=PROJECT) if event["seq"] > last_seq]
    (event,) = events
    assert (event["event_type"], event["task_id"], event["attempt_no"]) == ("task.spec_amended", "candidate", 1)
    assert event["payload"] == {
        "in_place": True, "feedback": True, "objective_append": True, "verification": {"command_names": ["smoke"]},
    }
    scheduler.resume_run(project_id=PROJECT, run_id=run_id, reset_counters=False)
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    assert claim["attempt_no"] == 1
    assert claim["task_spec"]["verification"] == verification
    assert claim["task_spec"]["objective"]["summary"].endswith("Exercise the queue path.")
    assert claim["task_spec"]["context_pack"]["followup_prompt"] == "Use the new check"


def test_dependency_blocked_task_waits_for_its_dependency_after_revision(broker):
    scheduler, run_id = broker
    prerequisite = task(run_id, "prerequisite", sandbox_mode="read-only")
    prerequisite["task_type"] = "VERIFY"
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[
        prerequisite, task(run_id, depends_on=["prerequisite"]),
    ])

    result = scheduler.retry_failed_task(
        project_id=PROJECT, task_id="candidate", spec_patch={"objective_append": "Check the dependency output."},
    )

    assert result["in_place"] is True
    assert result["status"] == stored(scheduler)["status"] == "BLOCKED_DEPS"
    (parent,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT], max_items=2)
    assert parent["task_spec"]["task_id"] == "prerequisite"
    scheduler.submit_report(make_report(parent, idempotency_key="prerequisite"))
    assert scheduler.accept_and_merge_task(project_id=PROJECT, task_id="prerequisite")["merged"]
    assert stored(scheduler)["status"] == "QUEUED"
    (child,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    assert child["task_spec"]["task_id"] == "candidate"
    assert child["task_spec"]["objective"]["summary"].endswith("Check the dependency output.")


def test_reassignment_requires_owner_and_delegate_edge_and_notifies_workers(broker):
    scheduler, run_id = broker
    owner, other_brain = "owner", "other-brain"
    scheduler.create_brain(owner, "Owner", [PROJECT])
    scheduler.create_brain(other_brain, "Other", [PROJECT])
    scheduler.set_run_owner(run_id, owner)
    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {owner: [ORIGINAL_AGENT], other_brain: [NEXT_AGENT]}})
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, brain_id=owner, tasks=[task(run_id)])
    before = stored(scheduler)
    revision = {"project_id": PROJECT, "task_id": "candidate", "next_target_agent": NEXT_AGENT}

    with pytest.raises(BrainOwnershipError, match="Only the owning Brain"):
        scheduler.retry_failed_task(**revision, brain_id=other_brain)
    with pytest.raises(PolicyViolationError, match=f"forbids Brain.*{NEXT_AGENT}"):
        scheduler.retry_failed_task(**revision, brain_id=owner)
    assert stored(scheduler) == before

    scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {owner: [ORIGINAL_AGENT, NEXT_AGENT]}})
    with patch.object(scheduler, "_notify_workers_of_queued", wraps=scheduler._notify_workers_of_queued) as notify:
        result = scheduler.retry_failed_task(**revision, brain_id=owner)
        notify.assert_called_once_with(["candidate"])
    assert result["target_agent"] == NEXT_AGENT
    (amendment,) = [e for e in scheduler.list_events_since(project_id=PROJECT) if e["event_type"] == "task.spec_amended"]
    assert amendment["payload"]["target_agent"] == {"from": ORIGINAL_AGENT, "to": NEXT_AGENT}
    assert scheduler.claim_tasks(node_id="old-node", executor_ids=[ORIGINAL_AGENT]) == []
    (claim,) = scheduler.claim_tasks(node_id="new-node", executor_ids=[NEXT_AGENT])
    assert claim["task_spec"]["target_agent"] == NEXT_AGENT
    assert claim["attempt_no"] == 1


def test_operator_can_reassign_to_a_registered_executor(broker):
    scheduler, run_id = broker
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "new-node", "host_os": "windows", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": NEXT_AGENT, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
            "permission_gaps": NO_GAPS,
            "capabilities": [], "max_concurrency": 1, "current_load": 0,
        }],
    })
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])

    result = scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", next_target_agent=NEXT_AGENT)

    assert result["in_place"] is True
    assert scheduler.claim_tasks(node_id="old-node", executor_ids=[ORIGINAL_AGENT]) == []
    (claim,) = scheduler.claim_tasks(node_id="new-node", executor_ids=[NEXT_AGENT])
    assert claim["task_spec"]["target_agent"] == NEXT_AGENT


@pytest.mark.parametrize("via_review", [False, True])
def test_feedback_preserves_the_queued_attempts_continuation(broker, via_review):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    (first,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    report = make_report(first, idempotency_key="first-attempt")
    scheduler.submit_report({**report, "session_id": "first-session"})
    if via_review:
        scheduler.reject_and_requeue_task(project_id=PROJECT, task_id="candidate", review_feedback="Initial feedback")
    else:
        scheduler.cancel_task(project_id=PROJECT, task_id="candidate")
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", feedback="Initial feedback")
    before = scheduler.storage.loads(stored(scheduler)["retry_context_json"])

    scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", feedback="Revised feedback")

    context = scheduler.storage.loads(stored(scheduler)["retry_context_json"])
    assert context["feedback"] == "Revised feedback"
    if not via_review:
        assert before["pushed_branch"] == first["branch"]
        assert context == {**before, "feedback": "Revised feedback"}
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    assert claim["attempt_no"] == 2
    assert claim["task_spec"]["context_pack"]["resume_from_branch"] == first["branch"]
    assert claim["task_spec"]["context_pack"]["resume_session_id"] == "first-session"
    assert claim["task_spec"]["context_pack"]["followup_prompt"] == "Revised feedback"


def test_invalid_verification_leaves_spec_and_audit_unchanged(broker):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    before = stored(scheduler)
    events = scheduler.list_events_since(project_id=PROJECT)
    invalid = task(run_id, verify_cmd="Run focused tests for the affected module.")["verification"]
    with pytest.raises(VerificationCommandError, match="executable command"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", spec_patch={"verification": invalid})
    assert stored(scheduler) == before
    assert scheduler.list_events_since(project_id=PROJECT) == events


@pytest.mark.parametrize("status", ["LEASED", "RUNNING", "IN_REVIEW"])
def test_claimed_task_rejects_revision_and_keeps_its_snapshot(broker, status):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    (claim,) = scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    if status == "RUNNING":
        scheduler.heartbeat_task(task_id="candidate", lease_id=claim["lease_id"])
    elif status == "IN_REVIEW":
        scheduler.submit_report(make_report(claim, idempotency_key="review"))
    before = stored(scheduler)
    assert before["status"] == status
    with pytest.raises(StateConflictError, match=status):
        scheduler.retry_failed_task(
            project_id=PROJECT, task_id="candidate", spec_patch={"objective_append": "Do not apply."},
        )
    assert stored(scheduler) == before


@pytest.mark.parametrize("removed_table", ["attempts", "leases"])
def test_queued_status_cannot_hide_a_claim_record(broker, removed_table):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    scheduler.claim_tasks(node_id="node", executor_ids=[ORIGINAL_AGENT])
    with scheduler.storage.transaction() as conn:
        conn.execute("UPDATE tasks SET status = 'QUEUED', current_lease_id = NULL WHERE task_id = 'candidate'")
        conn.execute(f"DELETE FROM {removed_table} WHERE task_id = 'candidate'")
    before = stored(scheduler)
    with pytest.raises(StateConflictError, match="already been claimed"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", feedback="Do not apply")
    assert stored(scheduler) == before


@pytest.mark.parametrize(("options", "message"), [
    ({"resume_from_attempt": 1}, "resume_from_attempt"),
    ({"fresh": True}, "fresh=true"),
])
def test_queued_revision_rejects_resume_options(broker, options, message):
    scheduler, run_id = broker
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[task(run_id)])
    before = stored(scheduler)
    with pytest.raises(ValueError, match=f"unclaimed task.*{message}"):
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", **options)
    assert stored(scheduler) == before


@pytest.mark.parametrize("blocked", [False, True])
@pytest.mark.parametrize("options", [
    {},
    {"next_target_agent": ORIGINAL_AGENT},
    {"feedback": "  \n\t "},
    {"note": "   "},
    {"next_target_agent": ORIGINAL_AGENT, "feedback": " ", "note": "\n"},
])
def test_empty_revision_of_unclaimed_task_is_a_conflict(broker, options, blocked):
    scheduler, run_id = broker
    if blocked:
        prerequisite = task(run_id, "prerequisite", sandbox_mode="read-only")
        prerequisite["task_type"] = "VERIFY"
        tasks = [prerequisite, task(run_id, depends_on=["prerequisite"])]
    else:
        tasks = [task(run_id)]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=tasks)
    status = "BLOCKED_DEPS" if blocked else "QUEUED"
    before = stored(scheduler)
    assert before["status"] == status
    events_before = len(scheduler.list_events_since(project_id=PROJECT))

    with pytest.raises(StateConflictError) as raised:
        scheduler.retry_failed_task(project_id=PROJECT, task_id="candidate", **options)

    message = str(raised.value)
    assert status in message
    for option in ("next_target_agent", "spec_patch", "feedback"):
        assert option in message
    after = stored(scheduler)
    assert after == before
    assert (after["spec_json"], after["attempt_no"]) == (before["spec_json"], before["attempt_no"])
    assert len(scheduler.list_events_since(project_id=PROJECT)) == events_before
