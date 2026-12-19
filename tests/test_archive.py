"""F8 / B8 / F15: cancelling runs and archiving projects, runs and tasks; nothing is deleted."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from helpers import make_report, sample_project_cfg, sample_task

from ma_broker.scheduler import BrokerScheduler, StateConflictError
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

PID = "arch"
WORKER = "local-mock-1"


@pytest.fixture
def sched(tmp_path):
    cfg = BrokerConfig(data_dir=tmp_path / "broker", allow_loopback_dev=True)
    storage = BrokerStorage(cfg.db_path)
    scheduler = BrokerScheduler(storage, cfg)
    scheduler.register_project(sample_project_cfg(PID))
    try:
        yield scheduler
    finally:
        storage.close()


def submit(sched, run_id, *task_ids, depends_on=None):
    tasks = [sample_task(project_id=PID, run_id=run_id, task_id=t, title=f"Task {t}") for t in task_ids]
    if depends_on:
        tasks[-1]["depends_on"] = depends_on
    sched.submit_task_dag(project_id=PID, run_id=run_id, tasks=tasks)


def status(sched, table, key, value):
    return sched.storage.query_one(f"SELECT status FROM {table} WHERE {key} = ?", (value,))["status"]


def test_cancel_run_closes_every_open_task_and_its_attempt(sched):
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    submit(sched, run_id, "t1", "t2", depends_on=["t1"])
    (claim,) = sched.claim_tasks(node_id="n1", executor_ids=[WORKER], max_items=1)
    result = sched.cancel_run(project_id=PID, run_id=run_id, reason="changed plans")
    assert result["cancelled_task_ids"] == ["t1", "t2"]
    assert status(sched, "runs", "run_id", run_id) == "ABORTED"
    assert {status(sched, "tasks", "task_id", t) for t in ("t1", "t2")} == {"CANCELLED"}
    attempt = sched.storage.query_one("SELECT status, finished_at FROM attempts WHERE task_id = 't1'")
    assert attempt["status"] == "CANCELLED" and attempt["finished_at"]
    # The old attempt can no longer report into the cancelled run.
    with pytest.raises(StateConflictError, match="expired/invalid lease"):
        sched.submit_report(make_report(claim, idempotency_key="late"))
    assert status(sched, "tasks", "task_id", "t1") == "CANCELLED"
    with pytest.raises(StateConflictError, match="already ABORTED"):
        sched.cancel_run(project_id=PID, run_id=run_id)
    events = [e["event_type"] for e in sched.list_events_since(project_id=PID)]
    assert "run.aborted" in events and events.count("task.cancelled") == 2


def test_an_empty_run_can_be_cancelled(sched):
    run_id = sched.create_or_update_run(project_id=PID, goal="never used")["run_id"]
    assert sched.cancel_run(project_id=PID, run_id=run_id)["cancelled_task_ids"] == []
    assert status(sched, "runs", "run_id", run_id) == "ABORTED"


def test_cancelling_the_last_open_run_closes_its_circuit(sched):
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    sched.trip_circuit_breaker(project_id=PID, run_id=run_id, reason="stop")
    sched.cancel_run(project_id=PID, run_id=run_id)
    assert sched.get_project(PID)["circuit_state"] == "CLOSED"


def test_archive_guards_and_default_hiding(sched):
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    submit(sched, run_id, "t1")
    with pytest.raises(StateConflictError, match="only finished or cancelled runs"):
        sched.set_run_archived(project_id=PID, run_id=run_id, archived=True)
    with pytest.raises(StateConflictError, match="only finished tasks"):
        sched.set_task_archived(project_id=PID, task_id="t1", archived=True)
    with pytest.raises(StateConflictError, match="still has open run"):
        sched.set_project_archived(project_id=PID, archived=True)

    sched.cancel_run(project_id=PID, run_id=run_id)
    assert sched.set_task_archived(project_id=PID, task_id="t1", archived=True)["changed"]
    assert sched.set_run_archived(project_id=PID, run_id=run_id, archived=True)["changed"]
    assert not sched.set_run_archived(project_id=PID, run_id=run_id, archived=True)["changed"]  # idempotent

    overview = sched.get_project_runs_overview(PID)
    assert overview["runs"] == []
    full = sched.get_project_runs_overview(PID, include_archived=True)
    (run,) = full["runs"]
    assert run["archived_at"] and run["tasks"][0]["archived_at"]
    assert sched.get_project_snapshot(PID)["active_run"] is None
    # Nothing is deleted: the attempt history and events are intact.
    assert sched.storage.query_one("SELECT COUNT(*) AS n FROM events WHERE run_id = ?", (run_id,))["n"] > 0

    sched.set_run_archived(project_id=PID, run_id=run_id, archived=False)
    assert [r["run_id"] for r in sched.get_project_runs_overview(PID)["runs"]] == [run_id]


def test_an_archived_project_refuses_new_work(sched):
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    sched.cancel_run(project_id=PID, run_id=run_id)
    sched.set_project_archived(project_id=PID, archived=True)
    assert sched.list_projects() == []
    assert [p["project_id"] for p in sched.list_projects(include_archived=True)] == [PID]
    with pytest.raises(StateConflictError, match="archived"):
        sched.create_or_update_run(project_id=PID, goal="again")
    sched.set_project_archived(project_id=PID, archived=False)
    sched.create_or_update_run(project_id=PID, goal="again")


def test_run_ids_cannot_cross_projects(sched):
    """F15: an upsert with another project's run ID is refused instead of rewriting that run."""
    sched.register_project(sample_project_cfg("other"))
    sched.create_or_update_run(project_id=PID, goal="mine", run_id="shared-id")
    with pytest.raises(StateConflictError, match="belongs to project 'arch'"):
        sched.create_or_update_run(project_id="other", goal="theirs", run_id="shared-id")
    assert sched.get_run("shared-id")["goal"] == "mine"


def test_studio_routes(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "b"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg(PID))
    sched.register_project(sample_project_cfg("other"))
    run_id = sched.create_or_update_run(project_id=PID, goal="g")["run_id"]
    submit(sched, run_id, "t1")
    try:
        with TestClient(app) as client:
            assert client.post(f"/api/live/runs/{run_id}/archive", json={}).status_code == 409
            assert client.post(f"/api/live/runs/{run_id}/cancel", json={"project_id": "other"}).status_code == 409
            assert client.post("/api/live/runs/nope/cancel", json={}).status_code == 404
            cancelled = client.post(f"/api/live/runs/{run_id}/cancel", json={"reason": "stop"})
            assert cancelled.status_code == 200 and cancelled.json()["status"] == "ABORTED"
            assert client.post("/api/live/tasks/t1/archive", json={"archived": True}).status_code == 200
            assert client.post(f"/api/live/runs/{run_id}/archive", json={"archived": "yes"}).status_code == 400
            assert client.post(f"/api/live/runs/{run_id}/archive", json={"archived": True}).status_code == 200
            assert client.get("/api/live/snapshot", params={"project_id": PID}).json()["snapshot"]["runs"] == []
            shown = client.get("/api/live/snapshot", params={"project_id": PID, "include_archived": 1}).json()
            assert [r["run_id"] for r in shown["snapshot"]["runs"]] == [run_id]
            assert client.post(f"/api/live/projects/{PID}/archive", json={"archived": True}).status_code == 200
            assert PID not in [p["project_id"] for p in client.get("/api/live/status").json()["projects"]]
            assert client.post("/api/live/projects/missing/archive", json={}).status_code == 404
    finally:
        app.state.storage.close()
