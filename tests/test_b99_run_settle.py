"""Brain cancellation defers run settlement until a turn boundary."""

import time
from pathlib import Path

import pytest

from helpers import sample_project_cfg, sample_task
from ma_broker.scheduler import ACTIONABLE_EVENT_TYPES, BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso


PROJECT = "demo"
BRAIN = "planner-a"
OTHER_BRAIN = "planner-b"


@pytest.fixture
def scheduler(tmp_path):
    config = BrokerConfig(data_dir=tmp_path, allow_loopback_dev=True)
    storage = BrokerStorage(config.db_path)
    try:
        scheduler = BrokerScheduler(storage, config)
        scheduler.register_project(sample_project_cfg(PROJECT))
        for brain_id in (BRAIN, OTHER_BRAIN):
            scheduler.create_brain(brain_id, brain_id, [PROJECT])
        scheduler.set_topology_policy(PROJECT, {"brain_dispatch": {BRAIN: ["local-mock-1"]}})
        yield scheduler
    finally:
        storage.close()


def _new_run(scheduler, brain_id=BRAIN):
    return scheduler.create_or_update_run(project_id=PROJECT, goal="plan work", brain_id=brain_id)["run_id"]


def _spec(run_id, task_id):
    return sample_task(project_id=PROJECT, run_id=run_id, task_id=task_id, title=task_id)


def _events(scheduler, run_id, event_type):
    return [
        event for event in scheduler.list_events_since(project_id=PROJECT)
        if event["run_id"] == run_id and event["event_type"] == event_type
    ]


def _cancel_dag(scheduler, run_id, *task_ids, brain_id=BRAIN):
    specs = [_spec(run_id, task_id) for task_id in task_ids]
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=specs)
    for task_id in task_ids:
        result = scheduler.cancel_task(project_id=PROJECT, task_id=task_id, brain_id=brain_id)
        assert result == {"cancelled": True, "previous_state": "QUEUED"}


def test_brain_can_submit_replacements_before_awaiting(scheduler):
    run_id = _new_run(scheduler)
    _cancel_dag(scheduler, run_id, "first", "second")
    run = scheduler.get_run(run_id)
    assert (run["status"], run["finished_at"]) == ("ACTIVE", None)
    assert _events(scheduler, run_id, "run.completed") == []

    result = scheduler.submit_task_dag(
        project_id=PROJECT, run_id=run_id, tasks=[_spec(run_id, "replacement")], brain_id=BRAIN,
    )
    assert result["queued_task_ids"] == ["replacement"]
    scheduler.record_brain_await(BRAIN)
    assert scheduler.get_run(run_id)["status"] == "ACTIVE"
    assert _events(scheduler, run_id, "run.reopened") == []
    assert _events(scheduler, run_id, "run.completed") == []


def test_await_start_settles_only_the_brains_settled_runs(scheduler):
    run_ids = [_new_run(scheduler) for _ in range(2)]
    for index, run_id in enumerate(run_ids):
        _cancel_dag(scheduler, run_id, f"cancelled-{index}")
    empty_run_id = _new_run(scheduler)
    subscriber = scheduler.subscribe_events()

    scheduler.record_brain_await(OTHER_BRAIN)
    scheduler.record_brain_await(BRAIN, last_event_seq=0)
    assert all(scheduler.get_run(run_id)["status"] == "ACTIVE" for run_id in run_ids)
    assert subscriber.empty()

    scheduler.record_brain_await(BRAIN)
    assert {subscriber.get_nowait()["run_id"] for _ in run_ids} == set(run_ids)
    scheduler.record_brain_await(BRAIN)
    assert subscriber.empty()
    assert scheduler.get_run(empty_run_id)["status"] == "ACTIVE"
    for run_id in run_ids:
        assert scheduler.get_run(run_id)["status"] == "COMPLETED"
        (completed,) = _events(scheduler, run_id, "run.completed")
        assert completed["severity"] == "SUCCESS"


def test_successful_managed_turn_settles_the_run(scheduler, tmp_path):
    scheduler.register_worker({
        "schema_version": "1.0", "node_id": "brain-node", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": BRAIN, "executor_type": "codex", "adapter_mode": "cli_exec", "health": "READY",
            "health_detail": "", "capabilities": ["static_review"], "max_concurrency": 1, "current_load": 0,
        }],
    })
    scheduler.set_brain_managed(BRAIN, enabled=True, workdir=str(tmp_path))
    scheduler.post_operator_message(BRAIN, PROJECT, "hello")
    (turn,) = scheduler.schedule_brain_turns()
    run_id = _new_run(scheduler)
    _cancel_dag(scheduler, run_id, "cancelled")

    scheduler.record_diagnostic_result(
        diag_id=turn["diag_id"], reporting_node_id="brain-node",
        result={"status": "FAILED", "turn_state": "FAILED"},
    )
    assert scheduler.get_run(run_id)["status"] == "ACTIVE"
    assert _events(scheduler, run_id, "run.completed") == []

    scheduler.post_operator_message(BRAIN, PROJECT, "Check the run")
    (retry,) = scheduler.schedule_brain_turns(now_ts=time.time() + 120)
    subscriber = scheduler.subscribe_events()
    scheduler.record_diagnostic_result(
        diag_id=retry["diag_id"], reporting_node_id="brain-node",
        result={"status": "PASSED", "turn_state": "IDLE"},
    )
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    (completed,) = _events(scheduler, run_id, "run.completed")
    assert completed["severity"] == "SUCCESS"
    assert subscriber.get_nowait() == completed


@pytest.mark.parametrize("owner", [BRAIN, None])
def test_operator_cancel_completes_the_run_immediately(scheduler, owner):
    run_id = _new_run(scheduler, owner)
    _cancel_dag(scheduler, run_id, "cancelled", brain_id=None)
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    (completed,) = _events(scheduler, run_id, "run.completed")
    assert completed["payload"]["cancelled_task_id"] == "cancelled"


@pytest.mark.parametrize(("submitter", "actor_kind"), [(BRAIN, "claude_brain"), (None, "human")])
def test_submission_reopens_completed_run_once(scheduler, submitter, actor_kind):
    run_id = _new_run(scheduler)
    _cancel_dag(scheduler, run_id, "cancelled", brain_id=None)
    finished_at = scheduler.get_run(run_id)["finished_at"]
    assert finished_at is not None

    old_spec = _spec(run_id, "cancelled")
    scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=[old_spec], brain_id=submitter)
    assert scheduler.get_run(run_id)["status"] == "COMPLETED"
    assert _events(scheduler, run_id, "run.reopened") == []

    specs = [old_spec, _spec(run_id, "new-1"), _spec(run_id, "new-2")]
    for _ in range(2):
        scheduler.submit_task_dag(project_id=PROJECT, run_id=run_id, tasks=specs, brain_id=submitter)
    run = scheduler.get_run(run_id)
    assert (run["status"], run["finished_at"]) == ("ACTIVE", None)
    (event,) = _events(scheduler, run_id, "run.reopened")
    assert event["severity"] == "INFO"
    assert event["actor"] == {"kind": actor_kind, "id": submitter or "operator"}
    assert event["payload"] == {"previous_finished_at": finished_at, "new_task_count": 2}


def test_run_reopened_is_a_studio_event_without_a_brain_decision():
    core = Path(__file__).resolve().parents[1] / "src" / "ma_studio" / "static" / "js" / "core.js"
    event_types = core.read_text(encoding="utf-8").split("const BROKER_SSE_EVENT_TYPES = [", 1)[1].split("];", 1)[0]
    assert '"run.reopened"' in event_types
    assert "run.reopened" not in ACTIONABLE_EVENT_TYPES
